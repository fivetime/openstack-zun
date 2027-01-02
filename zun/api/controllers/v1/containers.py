# Copyright 2013 UnitedStack Inc.
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import contextlib
import datetime
import shlex

import jsonschema
from neutronclient.common import exceptions as n_exc
from oslo_db import exception as db_exc
from oslo_log import log as logging
from oslo_serialization import jsonutils
from oslo_utils import excutils
from oslo_utils import strutils
from oslo_utils import timeutils
from oslo_utils import uuidutils
import pecan

from zun.api.controllers import base
from zun.api.controllers import link
from zun.api.controllers.v1 import collection
from zun.api.controllers.v1 import moves as moves_controller
from zun.api.controllers.v1.schemas import containers as schema
from zun.api.controllers.v1.schemas import parameter_types
from zun.api.controllers.v1.views import actions_view
from zun.api.controllers.v1.views import containers_view as view
from zun.api.controllers import versions
from zun.api import utils as api_utils
from zun.api import validation
from zun.common import consts
from zun.common import context as zun_context
from zun.common import exception
from zun.common.i18n import _
from zun.common import name_generator
from zun.common.policies import container as policies
from zun.common import policy
from zun.common import quota
from zun.common import utils
import zun.conf
from zun.compute import move
from zun.db import api as dbapi
from zun.network import model as network_model
from zun.network import neutron
from zun import objects
from zun.pci import request as pci_request
from zun.volume import at_start as at_start_volumes
from zun.volume import cinder_api as cinder
from zun.volume import manila

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)
QUOTAS = quota.QUOTAS

#: How long a resize that was only asked for keeps its share of the quota.
#: The node is slower than this only if it never does it.
_RESIZE_HELD_SECONDS = 300


def check_policy_on_container(container, action):
    context = pecan.request.context
    policy.enforce(context, action, container, action=action)


def drop_unplaced(context, *records):
    """Remove the records of a container, or a capsule, that is on no node.

    No node holds it, so there is nobody to ask: the records go. Unless
    a node is making it this moment. Its host is written when the node
    takes the resources for it, and the volumes are attached before
    that and written against the record -- the database then refuses to
    let the record go, until the node, finding it marked for deletion,
    has undone what it did. A moment to come back after: 409, where it
    was this service failing, 500, some seconds long.
    """
    try:
        for record in records:
            record.destroy(context)
    except db_exc.DBReferenceError:
        raise exception.Conflict(_(
            "%s is being created on a node and cannot be deleted this "
            "moment; try again shortly") % records[-1].uuid)


def _made_for_a_container(context, cinder_volume_id):
    """Whether this volume was made for a container that still has it.

    Then it is handed on (1.92): a client that replaces a container and
    keeps its data creates the new one with the old one's volume, deletes
    the old one, starts the new one. The volume is deleted with the last
    container that has it, so the old one leaves it, and it is then the
    new one's as it was the old one's -- never a volume left to nobody.
    """
    return dbapi.is_volume_made_for_a_container(context, cinder_volume_id)


class ContainerCollection(collection.Collection):
    """API representation of a collection of containers."""

    fields = {
        'containers',
        'next'
    }

    """A list containing containers objects"""

    def __init__(self, **kwargs):
        super(ContainerCollection, self).__init__(**kwargs)
        self._type = 'containers'

    @staticmethod
    def convert_with_links(rpc_containers, limit, url=None,
                           expand=False, sizes=None, **kwargs):
        context = pecan.request.context
        collection = ContainerCollection()
        sizes = sizes or {}
        hosts = view.host_statuses(context, rpc_containers)
        mounts = view.mounts_of_each(context, rpc_containers)
        collection.containers = \
            [view.format_container(context, url, p,
                                   usage=sizes.get(p.uuid), hosts=hosts,
                                   mounts=mounts[p.uuid])
             for p in rpc_containers]
        collection.next = collection.get_next(limit, url=url, **kwargs)
        return collection


class ContainersActionsController(base.Controller):
    """Controller for Container Actions."""

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def get_all(self, container_ident, **kwargs):
        """Retrieve a list of container actions."""
        context = pecan.request.context
        policy.enforce(context, "container:actions",
                       action="container:actions")
        container = api_utils.get_resource('Container', container_ident)
        actions_raw = objects.ContainerAction.get_by_container_uuid(
            context, container.uuid)
        actions = [actions_view.format_action(a) for a in actions_raw]

        return {"containerActions": actions}

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def get_one(self, container_ident, request_ident, **kwargs):
        """Retrieve information about the action."""

        context = pecan.request.context
        policy.enforce(context, "container:actions",
                       action="container:actions")
        container = api_utils.get_resource('Container', container_ident)
        action = objects.ContainerAction.get_by_request_id(
            context, container.uuid, request_ident)

        if action is None:
            raise exception.ResourceNotFound(name="Action", id=request_ident)

        action_id = action.id
        action = actions_view.format_action(action)
        show_traceback = False
        if policy.enforce(context, "container:action:events",
                          do_raise=False, action="container:action:events"):
            show_traceback = True

        events_raw = objects.ContainerActionEvent.get_by_action(context,
                                                                action_id)
        action['events'] = [actions_view.format_event(evt, show_traceback)
                            for evt in events_raw]
        return action


def _wants_size(kwargs):
    """Whether the caller asked for writable-layer sizes (API 1.55)."""
    size = kwargs.pop('size', None)
    if size is None:
        return False
    api_utils.version_check('size', '1.55')
    try:
        return strutils.bool_from_string(size, strict=True)
    except ValueError:
        raise exception.InvalidValue(_('size must be true or false'))


def _sizes(context, containers):
    """size_rw of each container, measured now, by uuid.

    Only for a caller that asked: measuring walks each writable layer on
    disk. A container whose node could not be asked keeps no entry, and
    reads as null -- unknown, which zero would not be.
    """
    compute_api = pecan.request.compute_api
    sizes, failed = compute_api.container_sizes(
        context, [c for c in containers if c.host])
    if failed:
        LOG.warning('sizes unknown for containers on %s', sorted(failed))
    return sizes


def _raw_stats(context, container, interval):
    """The container's counters, read now; two readings with an interval.

    Asked of the node running it when a caller asks, never kept from a
    schedule. Without an interval it is one reading and the previous-
    reading fields are null: a caller computing a rate holds its own
    previous reading. With one, the node reads twice, `interval` seconds
    apart, and both readings come back -- what a one-shot `docker stats`
    needs, since it has no earlier reading of its own.
    """
    compute_api = pecan.request.compute_api
    readings, failed = compute_api.container_sample(
        context, [container], interval=interval)
    held = readings.get(container.uuid)
    if not held or not held.get('current'):
        if failed:
            raise exception.ContainerHostNotUp(container=container.uuid,
                                               host=container.host)
        raise exception.OperationNotSupported(_(
            'The runtime did not answer for container %s.') % container.uuid)
    current = dict(held['current'])
    previous = held.get('previous') or {}
    current['previous_timestamp'] = previous.get('timestamp')
    current['cpu'] = dict(current.get('cpu') or {})
    current['cpu']['previous_total_ns'] = (
        (previous.get('cpu') or {}).get('total_ns'))
    current['cpu']['previous_system_ns'] = (
        (previous.get('cpu') or {}).get('system_ns'))
    current['reported_at'] = current.get('timestamp')
    return current


def _share_to_mount(context, mount):
    """What a mount of a share is recorded as, for the host to mount it by.

    The share is named by its ID and nothing else is taken from the
    request: where it is exported is Manila's word, asked with the
    caller's own token, and the host asks again before it mounts.
    """
    share_id = mount.get('source')
    if not share_id:
        raise exception.InvalidValue(_(
            'a share is mounted by its ID, given as source'))
    refused = [key for key in ('size', 'read_bps', 'write_bps', 'read_iops',
                               'write_iops')
               if mount.get(key) is not None]
    if refused:
        raise exception.InvalidValue(_(
            '%s does not apply to a share') % ', '.join(refused))
    try:
        owner = manila.share_project(context, share_id)
        export = manila.preferred_export(context, share_id)
    except exception.ZunException as e:
        raise exception.InvalidValue(_(
            'share %(share)s could not be read: %(err)s')
            % {'share': share_id, 'err': e})
    if owner != context.project_id:
        raise exception.InvalidValue(_(
            'share %s is not one of this project') % share_id)
    if not export:
        raise exception.InvalidValue(_(
            'share %s is exported nowhere yet') % share_id)
    return jsonutils.dumps({'shareID': share_id, 'export': export})


def _check_contents_size(contents, destination):
    """Refuse a contents file larger than the node will write (1.54).

    The file is written to the node's own disk, which every container on
    the node shares. The encoded size bounds the decoded one from above,
    so the decoded size is only worked out when it could matter.
    """
    limit = CONF.volume.max_contents_size
    if not contents or len(contents) <= limit:
        return
    try:
        size = len(utils.decode_file_data(contents))
    except Exception:                                       # noqa: BLE001
        size = len(contents)
    if size > limit:
        raise exception.InvalidValue(_(
            'The file for %(path)s is %(size)d bytes; the largest a '
            'container may be handed is %(limit)d') %
            {'path': destination, 'size': size, 'limit': limit})


def _commit_options(kwargs):
    """docker's commit options (1.54), only those that were given.

    `changes` arrives as Dockerfile instructions, one per line, and goes
    on as a list. `pause` is docker's: true unless told otherwise.
    """
    options = {}
    for key in ('message', 'author'):
        if kwargs.get(key):
            options[key] = kwargs[key]
    changes = [line.strip() for line in
               (kwargs.get('changes') or '').splitlines() if line.strip()]
    if changes:
        options['changes'] = changes
    if kwargs.get('pause') not in (None, ''):
        pause = strutils.bool_from_string(kwargs['pause'], strict=False)
        if not pause:
            options['pause'] = False
    return options


def _exec_timeout(timeout, run, interactive, detach):
    """How long a run exec may take, as asked (1.57).

    Only a command the request waits for has a timeout: a detached one is
    not waited for, and an interactive session lasts as long as whoever
    holds it. The ceiling is the operator's, because the request holds an
    API worker for as long as the command runs.
    """
    if not run or interactive or detach:
        raise exception.InvalidValue(_(
            'timeout is how long to wait for the command, and only a '
            'command that is run and waited for is waited for: it cannot '
            'be combined with detach or an interactive session'))
    try:
        timeout = int(timeout)
    except (TypeError, ValueError):
        raise exception.InvalidValue(_(
            'timeout is a number of seconds; %s is not one') % timeout)
    ceiling = CONF.api.max_execute_timeout
    if not 1 <= timeout <= ceiling:
        raise exception.InvalidValue(_(
            'timeout is between 1 and %(ceiling)d seconds here; '
            '%(timeout)d was asked for') %
            {'ceiling': ceiling, 'timeout': timeout})
    return timeout


def _session_options(stream, tty, user, workdir):
    """What a streamed command is run with, beyond its words (1.68).

    A terminal, a user, a directory and an environment, the last from the
    request's body: an address is written to logs, and an environment is
    where passwords are put. Only for a streamed command -- the others
    are made by calls that have no room for them, and a command run as
    somebody else than was asked is worse than one refused.
    """
    environment = None
    # A body that says it is JSON: a form of the same parameters is what
    # older clients send, and is read as parameters.
    if pecan.request.body and 'json' in (pecan.request.content_type or ''):
        try:
            environment = (pecan.request.json or {}).get('environment')
        except (ValueError, AttributeError):
            raise exception.InvalidValue(_(
                'the body of an execute is a JSON object'))
    asked = {'tty': tty, 'user': user, 'workdir': workdir,
             'environment': environment}
    asked = {k: v for k, v in asked.items() if v is not None}
    if not asked:
        return {}
    api_utils.version_check('tty', '1.68')
    if 'tty' in asked:
        try:
            asked['tty'] = strutils.bool_from_string(tty, strict=True)
        except ValueError:
            raise exception.InvalidValue(_('Valid tty values are: %s') %
                                         ', '.join(strutils.TRUE_STRINGS +
                                                   strutils.FALSE_STRINGS))
    if environment is not None:
        try:
            jsonschema.validate(environment,
                                parameter_types.exec_environment)
        except jsonschema.ValidationError as e:
            raise exception.InvalidValue(_(
                'environment is an object of names and their values: %s')
                % e.message)
    if not stream:
        raise exception.InvalidValue(_(
            'tty, user, workdir and environment are a streamed command\'s; '
            'ask for stream=true as well'))
    return asked


def _stream_options(stream, stdin, run, interactive, detach=False):
    """Whether to stream the command, and with stdin open (1.59).

    Only a command that is run and not waited for here: an interactive
    session already is a stream, with a terminal, and a detached command has
    nobody reading it. stdin without stream has nowhere to come from.
    """
    try:
        stream = strutils.bool_from_string(stream, strict=True)
        stdin = strutils.bool_from_string(stdin, strict=True)
    except ValueError:
        bools = ', '.join(strutils.TRUE_STRINGS + strutils.FALSE_STRINGS)
        raise exception.InvalidValue(_('Valid stream or stdin values are: '
                                       '%s') % bools)
    if stream or stdin:
        api_utils.version_check('stream', '1.59')
    if stdin and not stream:
        raise exception.InvalidValue(_(
            'stdin is written through a streamed exec; ask for stream=true '
            'as well'))
    if stream and (not run or interactive or detach):
        raise exception.InvalidValue(_(
            'stream runs the command and hands back where to read it; it '
            'cannot be combined with detach, run=false or an interactive '
            'session, which is a stream of its own'))
    return stream, stdin


class ContainersController(base.Controller):
    """Controller for Containers."""

    _custom_actions = {
        'start': ['POST'],
        'stop': ['POST'],
        'reboot': ['POST'],
        'rebuild': ['POST'],
        'pause': ['POST'],
        'unpause': ['POST'],
        'logs': ['GET'],
        'execute': ['POST'],
        'execute_resize': ['POST'],
        'kill': ['POST'],
        'rename': ['POST'],
        'attach': ['GET'],
        'resize': ['POST'],
        'resize_container': ['POST'],
        'top': ['GET'],
        'get_archive': ['GET'],
        'put_archive': ['POST'],
        'stats': ['GET'],
        'commit': ['POST'],
        'add_security_group': ['POST'],
        'network_detach': ['POST'],
        'network_attach': ['POST'],
        'network_list': ['GET'],
        'remove_security_group': ['POST'],
        'evacuate': ['POST'],
    }

    container_actions = ContainersActionsController()

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def get_all(self, **kwargs):
        """Retrieve a list of containers.

        """
        context = pecan.request.context
        policy.enforce(context, "container:get_all",
                       action="container:get_all")
        return self._get_containers_collection(**kwargs)

    def _get_containers_collection(self, **kwargs):
        context = pecan.request.context
        if utils.is_all_projects(kwargs):
            policy.enforce(context, "container:get_all_all_projects",
                           action="container:get_all_all_projects")
            context.all_projects = True
        # What the next page has to be asked for with too.
        asked = {key: kwargs[key] for key in ('all_projects', 'size')
                 if key in kwargs}
        kwargs.pop('all_projects', None)
        limit = api_utils.validate_limit(kwargs.pop('limit', None))
        sort_dir = api_utils.validate_sort_dir(kwargs.pop('sort_dir', 'asc'))
        sort_key = kwargs.pop('sort_key', 'id')
        resource_url = kwargs.pop('resource_url', None)
        expand = kwargs.pop('expand', None)
        wants_size = _wants_size(kwargs)
        fields = api_utils.listing_fields(kwargs)
        if fields:
            asked['fields'] = ','.join(fields)

        container_allowed_filters = ['name', 'image', 'project_id', 'user_id',
                                     'memory', 'host', 'task_state', 'status',
                                     'auto_remove', 'labels']
        filters = {}
        for filter_key in container_allowed_filters:
            if filter_key in kwargs:
                policy_action = policies.CONTAINER % ('get_one:' + filter_key)
                context.can(policy_action, might_not_exist=True)
                filter_value = kwargs.pop(filter_key)
                asked[filter_key] = filter_value
                if filter_key == 'labels':
                    # Given as `labels=k=v,other` -- a repeated query
                    # parameter is awkward for callers to build, and the
                    # values themselves never contain a comma.
                    filter_value = [item for item in
                                    str(filter_value).split(',') if item]
                filters[filter_key] = filter_value
        marker_obj = None
        marker = kwargs.pop('marker', None)
        if marker:
            marker_obj = objects.Container.get_by_uuid(context,
                                                       marker)
        if kwargs:
            unknown_params = [str(k) for k in kwargs]
            msg = _("Unknown parameters: %s") % ", ".join(unknown_params)
            raise exception.InvalidValue(msg)

        if fields:
            if wants_size or 'labels' in filters:
                # Both need more of each row than was asked for.
                raise exception.InvalidValue(_(
                    "fields cannot be asked for together with labels "
                    "or size"))
            listed = ContainerCollection()
            listed.containers = api_utils.list_fields(
                objects.Container, context, fields, limit, marker_obj,
                sort_key, sort_dir, filters=filters)
            listed.next = listed.get_next(limit, url=resource_url,
                                          sort_key=sort_key,
                                          sort_dir=sort_dir, **asked)
            return listed
        containers = objects.Container.list(context,
                                            limit,
                                            marker_obj,
                                            sort_key,
                                            sort_dir,
                                            filters=filters)
        sizes = _sizes(context, containers) if wants_size else None
        return ContainerCollection.convert_with_links(containers, limit,
                                                      url=resource_url,
                                                      expand=expand,
                                                      sizes=sizes,
                                                      sort_key=sort_key,
                                                      sort_dir=sort_dir,
                                                      **asked)

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def get_one(self, container_ident, **kwargs):
        """Retrieve information about the given container.

        :param container_ident: UUID or name of a container.
        """
        context = pecan.request.context
        if utils.is_all_projects(kwargs):
            policy.enforce(context, "container:get_one_all_projects",
                           action="container:get_one_all_projects")
            context.all_projects = True
        wants_size = _wants_size(kwargs)
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:get_one")
        if container.host:
            compute_api = pecan.request.compute_api
            try:
                container = compute_api.container_show(context, container)
            except exception.ContainerHostNotUp as e:
                # Answered from the record, which is an answer: not an
                # error of this service, and said of every look at a
                # container dockerd is slow to tell of.
                LOG.warning("Container %s is shown as its record has it: "
                            "%s", container.uuid, e)

        usage = (_sizes(context, [container]).get(container.uuid)
                 if wants_size else None)
        return view.format_container(context, pecan.request.host_url,
                                     container, usage=usage,
                                     mounts=view.mounts_of(context, container))

    def _generate_name_for_container(self):
        """Generate a random name like: zeta-22-container."""
        name_gen = name_generator.NameGenerator()
        name = name_gen.generate()
        return name + '-container'

    @base.Controller.api_version("1.1", "1.19")
    @pecan.expose('json')
    @api_utils.enforce_content_types(['application/json'])
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_create)
    @validation.validated(schema.legacy_container_create)
    def post(self, run=False, **container_dict):
        # NOTE(hongbin): We convert the representation of 'command' from
        # string to list. For example:
        # '"nginx" "-g" "daemon off;"' -> ["nginx", "-g", "daemon off;"]
        command = container_dict.pop('command', None)
        if command is not None:
            if isinstance(command, str):
                command = shlex.split(command)
            container_dict['command'] = command

        return self._do_post(run, **container_dict)

    @base.Controller.api_version("1.20", "1.35")  # noqa
    @pecan.expose('json')
    @api_utils.enforce_content_types(['application/json'])
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_create)
    @validation.validated(schema.container_create)
    def post(self, run=False, **container_dict):  # noqa
        interactive = container_dict.get('interactive')
        if interactive is not None:
            container_dict['tty'] = interactive
        return self._do_post(run, **container_dict)

    @base.Controller.api_version("1.36", "1.38")  # noqa
    @pecan.expose('json')
    @api_utils.enforce_content_types(['application/json'])
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_create)
    @validation.validated(schema.container_create)
    def post(self, run=False, **container_dict):  # noqa
        return self._do_post(run, **container_dict)

    @base.Controller.api_version("1.39", "1.39")  # noqa
    @pecan.expose('json')
    @api_utils.enforce_content_types(['application/json'])
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_create)
    @validation.validated(schema.container_create_v139)
    def post(self, run=False, **container_dict):  # noqa
        return self._do_post(run, **container_dict)

    @base.Controller.api_version("1.40")  # noqa
    @pecan.expose('json')
    @api_utils.enforce_content_types(['application/json'])
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_create)
    @validation.validated(schema.container_create_v140)
    def post(self, run=False, **container_dict):  # noqa
        return self._do_post(run, **container_dict)

    def _do_post(self, run=False, **container_dict):
        """Create or run a new container.

        :param run: if true, starts the container
        :param container_dict: a container within the request body.
        """
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        policy.enforce(context, "container:create",
                       action="container:create")

        if container_dict.get('security_groups'):
            # remove duplicate security_groups from list
            container_dict['security_groups'] = list(set(
                container_dict.get('security_groups')))
            for index, sg in enumerate(container_dict['security_groups']):
                security_group_id = self._check_security_group(context,
                                                               {'name': sg})
                container_dict['security_groups'][index] = security_group_id

        try:
            run = strutils.bool_from_string(run, strict=True)
            container_dict['interactive'] = strutils.bool_from_string(
                container_dict.get('interactive', False), strict=True)
        except ValueError:
            bools = ', '.join(strutils.TRUE_STRINGS + strutils.FALSE_STRINGS)
            raise exception.InvalidValue(_('Valid run or interactive '
                                           'values are: %s') % bools)

        auto_remove = container_dict.pop('auto_remove', None)
        if auto_remove is not None:
            api_utils.version_check('auto_remove', '1.3')
            try:
                container_dict['auto_remove'] = strutils.bool_from_string(
                    auto_remove, strict=True)
            except ValueError:
                bools = ', '.join(strutils.TRUE_STRINGS +
                                  strutils.FALSE_STRINGS)
                raise exception.InvalidValue(_('Valid auto_remove '
                                               'values are: %s') % bools)

        runtime = container_dict.pop('runtime', None)
        if runtime is not None:
            api_utils.version_check('runtime', '1.5')
            policy.enforce(context, "container:create:runtime",
                           action="container:create:runtime")
            container_dict['runtime'] = runtime

        hostname = container_dict.pop('hostname', None)
        if hostname is not None:
            api_utils.version_check('hostname', '1.9')
            container_dict['hostname'] = hostname

        nets = container_dict.get('nets', [])
        requested_networks = utils.build_requested_networks(context, nets)
        pci_req = self._create_pci_requests_for_sriov_ports(context,
                                                            requested_networks)

        healthcheck = container_dict.pop('healthcheck', {})
        if healthcheck:
            api_utils.version_check('healthcheck', '1.22')
            if healthcheck.get('disable') and healthcheck.get('cmd'):
                # docker refuses the pair too: "no healthcheck" and a
                # command to check with cannot both be meant.
                raise exception.InvalidValue(_(
                    'A healthcheck cannot both be disabled and given a '
                    'command'))
            healthcheck['test'] = healthcheck.pop('cmd', '')
            container_dict['healthcheck'] = healthcheck

        # API 1.53 switches. Validation accepts docker's spellings of a
        # boolean ("true", "False"); stored as booleans.
        for switch in ('read_only', 'init'):
            value = container_dict.pop(switch, None)
            if value is None:
                continue
            try:
                container_dict[switch] = strutils.bool_from_string(
                    value, strict=True)
            except ValueError:
                bools = ', '.join(strutils.TRUE_STRINGS +
                                  strutils.FALSE_STRINGS)
                raise exception.InvalidValue(
                    _('Valid %(name)s values are: %(bools)s')
                    % {'name': switch, 'bools': bools})

        mounts = container_dict.pop('mounts', [])
        if mounts:
            api_utils.version_check('mounts', '1.11')

        cpu_policy = container_dict.pop('cpu_policy', None)
        if cpu_policy == 'dedicated':
            # Refused here, where the caller is listening, rather than left
            # to fail in the compute's claim: the pinning pipeline behind
            # this value is not wired on either driver (no cpuset limit is
            # built for a create, the NUMA topology is keyed by socket and
            # collapses to one cpu on a virtual host, and the claim itself
            # trips on the types it is handed). Accepting it started a
            # container that never left Creating and said nothing.
            raise exception.InvalidValue(_(
                'cpu_policy "dedicated" is not supported on this cloud; '
                'leave it unset or use "shared"'))
        container_dict['cpu_policy'] = cpu_policy

        privileged = container_dict.pop('privileged', None)
        if privileged is not None:
            api_utils.version_check('privileged', '1.21')
            policy.enforce(context, "container:create:privileged",
                           action="container:create:privileged")
            try:
                container_dict['privileged'] = strutils.bool_from_string(
                    privileged, strict=True)
            except ValueError:
                bools = ', '.join(strutils.TRUE_STRINGS +
                                  strutils.FALSE_STRINGS)
                raise exception.InvalidValue(_('Valid privileged values '
                                               'are: %s') % bools)

        # Valiadtion accepts 'None' so need to convert it to None
        container_dict['image_driver'] = api_utils.string_or_none(
            container_dict.get('image_driver'))
        if not container_dict['image_driver']:
            container_dict['image_driver'] = CONF.default_image_driver
        # ⚠️ As for a capsule's containers: with the image cache the policy is
        # not judged by what is on the node, which tenants share. Images of
        # another driver do not go through it.
        if (container_dict.get('image_pull_policy') and not (
                CONF.image_cache.controller_url and
                CONF.image_cache.containers and
                container_dict['image_driver'] == 'docker')):
            policy.enforce(context, "container:create:image_pull_policy",
                           action="container:create:image_pull_policy")

        container_dict['project_id'] = context.project_id
        container_dict['user_id'] = context.user_id
        name = container_dict.get('name') or \
            self._generate_name_for_container()
        container_dict['name'] = name
        self._set_default_resource_limit(container_dict)
        if container_dict.get('restart_policy'):
            utils.check_for_restart_policy(container_dict)

        exposed_ports = container_dict.pop('exposed_ports', None)
        if exposed_ports is not None:
            api_utils.version_check('exposed_ports', '1.24')
            exposed_ports = utils.build_exposed_ports(exposed_ports)
            container_dict['exposed_ports'] = exposed_ports

        registry = container_dict.pop('registry', None)
        if registry:
            api_utils.version_check('registry', '1.31')
            registry = utils.get_registry(registry)
            container_dict['registry_id'] = registry.id

        requested_host = container_dict.pop('host', None)
        if requested_host:
            policy.enforce(context, "container:create:requested_destination",
                           action="container:create:requested_destination")

        container_dict['status'] = consts.CREATING
        extra_spec = {}
        extra_spec['hints'] = container_dict.get('hints', None)
        extra_spec['pci_requests'] = pci_req
        extra_spec['availability_zone'] = container_dict.get(
            'availability_zone')
        extra_spec['requested_host'] = requested_host
        # Only a host whose containers have a virtual machine that mounts
        # a share itself can run one that has one (ShareVolumeFilter).
        extra_spec['share_volumes'] = any(
            mount.get('type') == 'share' for mount in mounts or [])
        new_container = objects.Container(context, **container_dict)
        new_container.create_within(
            context, self._quota_limits(context, context.project_id))
        try:

            kwargs = {}
            kwargs['extra_spec'] = extra_spec
            kwargs['requested_networks'] = requested_networks
            kwargs['requested_volumes'] = (
                self._build_requested_volumes(context, new_container, mounts))
            if pci_req.requests:
                kwargs['pci_requests'] = pci_req
            kwargs['run'] = run
            compute_api.container_create(context, new_container, **kwargs)
        except Exception:
            # The record exists from the create above, and everything after
            # it can still refuse -- a volume in use is the common case. A
            # refusal that left the record behind left a container in
            # CREATING that no node had heard of: it held the name, could not
            # be stopped ("in Creating state"), and the caller's retry with
            # the same name was refused as a conflict with it. The record
            # goes with the request it belonged to.
            with excutils.save_and_reraise_exception():
                # Made from sizes for this create, which nothing will
                # attach now: the node that would delete them with the
                # container never hears of it.
                compute_api.delete_unused_volumes(
                    context, kwargs.get('requested_volumes'))
                try:
                    new_container.destroy(context)
                except Exception as exc:                    # noqa: BLE001
                    # By name: the uuid is a field create() sets, and
                    # reading a field that was never set raises.
                    LOG.warning('could not drop the record of %s after its '
                                'create was refused: %s',
                                container_dict.get('name'), exc)
        # Set the HTTP Location Header
        pecan.response.location = link.build_url('containers',
                                                 new_container.uuid)
        pecan.response.status = 202
        return view.format_container(context, pecan.request.host_url,
                                     new_container)

    @staticmethod
    def _quota_limits(context, project_id):
        quotas = QUOTAS.get_project_quotas(context, project_id, usages=False)
        return {name: quota['limit'] for name, quota in quotas.items()}

    @contextlib.contextmanager
    def _resize_within_quota(self, context, container, patch, waits=True):
        """Hold what a resize adds, from the check until the record has it.

        :param waits: The body ends with the resize done. If it only asks
                      for it, what is held stays until the record has the
                      new size or the time is up.
        """
        cpu = patch.get('cpu')
        memory = patch.get('memory')
        if cpu is None and memory is None:
            yield
            return
        held = dbapi.reserve_container_resize(
            context, container.uuid, cpu,
            int(memory) if memory is not None else None,
            self._quota_limits(context, container.project_id),
            timeutils.utcnow() + datetime.timedelta(
                seconds=_RESIZE_HELD_SECONDS))
        done = False
        try:
            yield
            done = True
        finally:
            if waits or not done:
                dbapi.release_container_resize(context, held)

    def _set_default_resource_limit(self, container_dict):
        # NOTE(kiennt): Default disk size will be set later.
        container_dict['disk'] = container_dict.get('disk')
        container_dict['memory'] = container_dict.get(
            'memory', CONF.default_memory)
        container_dict['memory'] = str(container_dict['memory'])
        container_dict['cpu'] = container_dict.get(
            'cpu', CONF.default_cpu)

    def _create_pci_requests_for_sriov_ports(self, context,
                                             requested_networks):
        pci_requests = objects.ContainerPCIRequests(requests=[])
        if not requested_networks:
            return pci_requests

        neutron_api = neutron.NeutronAPI(context)
        for request_net in requested_networks:
            phynet_name = None
            vnic_type = network_model.VNIC_TYPE_NORMAL

            if request_net.get('port'):
                vnic_type, phynet_name = self._get_port_vnic_info(
                    context, neutron_api, request_net['port'])
            pci_request_id = None
            if vnic_type in network_model.VNIC_TYPES_SRIOV:
                spec = {pci_request.PCI_NET_TAG: phynet_name}
                dev_type = pci_request.DEVICE_TYPE_FOR_VNIC_TYPE.get(vnic_type)
                if dev_type:
                    spec[pci_request.PCI_DEVICE_TYPE_TAG] = dev_type
                request = objects.ContainerPCIRequest(
                    count=1,
                    spec=[spec],
                    request_id=uuidutils.generate_uuid())
                pci_requests.requests.append(request)
                pci_request_id = request.request_id
            request_net['pci_request_id'] = pci_request_id
        return pci_requests

    def _get_port_vnic_info(self, context, neutron, port_id):
        """Retrieve port vnic info

        Invoked with a valid port_id.
        Return vnic type and the attached physical network name.
        """
        phynet_name = None
        port = self._show_port(context, port_id, neutron_client=neutron,
                               fields=['binding:vnic_type', 'network_id'])
        vnic_type = port.get('binding:vnic_type',
                             network_model.VNIC_TYPE_NORMAL)
        if vnic_type in network_model.VNIC_TYPES_SRIOV:
            net_id = port['network_id']
            phynet_name = self._get_phynet_info(context, net_id)
        return vnic_type, phynet_name

    def _show_port(self, context, port_id, neutron_client=None, fields=None):
        """Return the port for the client given the port id.

        :param context: Request context.
        :param port_id: The id of port to be queried.
        :param neutron_client: A neutron client.
        :param fields: The condition fields to query port data.
        :returns: A dict of port data.
                  e.g. {'port_id': 'abcd', 'fixed_ip_address': '1.2.3.4'}
        """
        if not neutron_client:
            neutron_client = neutron.NeutronAPI(context)
        if fields:
            result = neutron_client.show_port(port_id, fields=fields)
        else:
            result = neutron_client.show_port(port_id)
        return result.get('port')

    def _get_phynet_info(self, context, net_id):
        # NOTE(hongbin): Use admin context here because non-admin users are
        # unable to retrieve provider:* attributes.
        admin_context = zun_context.get_admin_context()
        neutron_api = neutron.NeutronAPI(admin_context)
        network = neutron_api.show_network(
            net_id, fields='provider:physical_network')
        net = network.get('network')
        phynet_name = net.get('provider:physical_network')
        return phynet_name

    def _build_requested_volumes(self, context, container, mounts):
        cinder_api = cinder.CinderAPI(context)
        made = []
        try:
            return self._build_requested_volumes_into(
                context, container, mounts, cinder_api, made)
        except Exception:
            # A volume made from a size for a mount before the one that
            # failed (the next size over quota, a volume given by ID in use)
            # was left in Cinder: nothing refers to it once the request
            # is refused.
            with excutils.save_and_reraise_exception():
                cinder_api.delete_unused_volumes(made)

    def _build_requested_volumes_into(self, context, container, mounts,
                                      cinder_api, made):
        requested_volumes = {container.uuid: []}
        for mount in mounts:
            volume_dict = {
                'cinder_volume_id': None,
                'auto_remove': False,
                'contents': None,
                'user_id': context.user_id,
                'project_id': context.project_id,
            }
            volume_type = mount.get('type', 'volume')
            cinder_type = mount.get('volume_type')
            if cinder_type:
                api_utils.version_check('volume_type', '1.64')
                if (volume_type != 'volume' or mount.get('source') or
                        not mount.get('size')):
                    # Refused, not passed over: an existing volume keeps
                    # the type it has, and a request that names another
                    # would be answered with a volume it did not ask for.
                    raise exception.InvalidValue(_(
                        'volume_type applies to a volume made from a size '
                        'only; a volume given as source has its type '
                        'already'))
            at_start = bool(mount.get('attach_at_start'))
            if at_start:
                api_utils.version_check('attach_at_start', '1.72')
                if volume_type != 'volume' or not (
                        mount.get('source') or mount.get('size')):
                    raise exception.InvalidValue(_(
                        'attach_at_start applies to a volume given as '
                        'source, or made from a size, only'))
                if not mount.get('source'):
                    # One made for the container (1.93): attached as it
                    # was made, it was the container's for good, and a
                    # stopped one kept it from the container that was to
                    # take its place.
                    api_utils.version_check(
                        'attach_at_start of a volume made from a size',
                        '1.93')
                volume_dict['contents'] = at_start_volumes.options()
            if volume_type == 'volume':
                if mount.get('source'):
                    volume = cinder_api.search_volume(mount['source'])
                    cinder_api.ensure_volume_usable(volume,
                                                    may_be_held=at_start)
                    volume_dict['cinder_volume_id'] = volume.id
                    volume_dict['volume_provider'] = 'cinder'
                    volume_dict['auto_remove'] = _made_for_a_container(
                        context, volume.id)
                elif mount.get('size'):
                    volume = cinder_api.create_volume(
                        mount['size'], volume_type=cinder_type)
                    made.append(volume.id)
                    cinder_api.ensure_volume_usable(volume)
                    volume_dict['cinder_volume_id'] = volume.id
                    volume_dict['volume_provider'] = 'cinder'
                    volume_dict['auto_remove'] = True
            elif volume_type == 'share':
                api_utils.version_check('share', '1.77')
                volume_dict['contents'] = _share_to_mount(context, mount)
                volume_dict['volume_provider'] = 'nfs'
            elif volume_type == 'bind':
                volume_dict['contents'] = mount.pop('source', '')
                volume_dict['volume_provider'] = 'local'
                _check_contents_size(volume_dict['contents'],
                                     mount['destination'])
            if volume_type != 'bind' and any(
                    mount.get(key) is not None
                    for key in ('mode', 'uid', 'gid')):
                raise exception.InvalidValue(_(
                    'mode, uid and gid apply to a file handed in as contents '
                    '(type bind) only'))

            volume_object = objects.Volume(context, **volume_dict)
            volume_object.create(context)
            volume_dict['volume_id'] = volume_object.id
            volume_dict['container_path'] = mount['destination']
            for io_key in ('read_bps', 'write_bps',
                           'read_iops', 'write_iops'):
                if mount.get(io_key) is not None:
                    volume_dict[io_key] = mount[io_key]
            volume_dict['read_only'] = bool(mount.get('read_only'))
            for key, field in (('mode', 'file_mode'), ('uid', 'file_uid'),
                               ('gid', 'file_gid')):
                if mount.get(key) is not None:
                    volume_dict[field] = int(mount[key])

            volmapp = objects.VolumeMapping(context, **volume_dict)
            requested_volumes[container.uuid].append(volmapp)

        return requested_volumes

    def _check_security_group(self, context, security_group):
        neutron_api = neutron.NeutronAPI(context)
        try:
            return neutron_api.find_resourceid_by_name_or_id(
                'security_group', security_group['name'], context.project_id)
        except n_exc.NeutronClientNoUniqueMatch:
            msg = _("Multiple security group matches found for name "
                    "%(name)s, use an ID to be more specific.") % {
                'name': security_group['name']}
            raise exception.Conflict(msg)
        except n_exc.NeutronClientException as e:
            if e.status_code == 404:
                msg = _("Security group %(name)s not found.") % {
                    'name': security_group['name']}
                raise exception.InvalidValue(msg)
            else:
                raise

    @base.Controller.api_version("1.1", "1.14")
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validated(schema.add_security_group)
    def add_security_group(self, container_ident, **security_group):
        """Add security group to an existing container.

        :param container_ident: UUID or Name of a container.
        :param security_group: security_group to be added to container.
        """

        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(
            container.as_dict(), "container:add_security_group")
        utils.validate_container_state(container, 'add_security_group')

        # check if security group already presnt in container
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        security_group_id = self._check_security_group(context, security_group)
        if security_group_id in container.security_groups:
            msg = _("Security group %(id)s has been added to container.") % {
                'id': security_group_id}
            raise exception.InvalidValue(msg)
        compute_api.add_security_group(context, container,
                                       security_group_id)
        pecan.response.status = 202

    @base.Controller.api_version("1.1", "1.14")
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validated(schema.remove_security_group)
    def remove_security_group(self, container_ident, **security_group):
        """Remove security group from an existing container.

        :param container_ident: UUID or Name of a container.
        :param security_group: security_group to be removed from container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(
            container.as_dict(), "container:remove_security_group")
        utils.validate_container_state(container, 'remove_security_group')

        context = pecan.request.context
        compute_api = pecan.request.compute_api
        security_group_id = self._check_security_group(context, security_group)
        if security_group_id not in container.security_groups:
            msg = _("Security group %(id)s was not added to container.") % {
                'id': security_group_id}
            raise exception.InvalidValue(msg)
        compute_api.remove_security_group(context, container,
                                          security_group_id)
        pecan.response.status = 202

    @staticmethod
    def _restart_policy_to_set(container, asked):
        """A restart policy for a container that exists, as it is kept.

        Checked as at the create. None is no policy, which is `no`. A
        container removed when it stops has nothing to restart, and the
        runtime refuses it one.
        """
        wanted = {'restart_policy': dict(asked or {'Name': 'no'})}
        utils.check_for_restart_policy(wanted)
        policy = {key: str(value)
                  for key, value in wanted['restart_policy'].items()
                  if value is not None}
        policy.setdefault('MaximumRetryCount', '0')
        if container.auto_remove and policy['Name'] != 'no':
            raise exception.InvalidValue(_(
                "A container that is removed when it stops cannot be "
                "given a restart policy"))
        return policy

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validated(schema.container_update)
    def patch(self, container_ident, **patch):
        """Update an existing container.

        :param container_ident: UUID or name of a container.
        :param patch: a json PATCH document to apply to this container.
        """
        container = api_utils.get_resource('Container', container_ident)
        context = pecan.request.context
        check_policy_on_container(container.as_dict(), "container:update")
        if 'labels' in patch:
            # Refused, not served ungated: an old client that got its
            # labels replaced would not have asked for it.
            api_utils.version_check('labels', '1.63')
        # Labels are of the record only, and can change whatever the state
        # of the container; the rest needs one that can be updated.
        if set(patch) - {'labels'}:
            utils.validate_container_state(container, 'update')
        if 'memory' in patch:
            patch['memory'] = str(patch['memory'])
        if 'cpu' in patch:
            patch['cpu'] = float(patch['cpu'])
        if 'name' in patch:
            patch['name'] = str(patch['name'])
        if 'restart_policy' in patch:
            api_utils.version_check('restart_policy', '1.69')
            patch['restart_policy'] = self._restart_policy_to_set(
                container, patch['restart_policy'])

        # swap joins cpu and memory in going through the compute service:
        # saving the row would leave the container running on the limit it
        # was created with, and nothing would ever reconcile the two. The
        # restart policy is the runtime's to act on as well.
        runtime_fields = ('memory', 'cpu', 'swap', 'restart_policy')
        if not any(f in patch for f in runtime_fields):
            for field, patch_val in patch.items():
                if getattr(container, field) != patch_val:
                    setattr(container, field, patch_val)
            container.save(context)
        else:
            compute_api = pecan.request.compute_api
            with self._resize_within_quota(context, container, patch):
                # The compute service updates what the runtime holds;
                # labels are not that.
                if 'labels' in patch:
                    container.labels = patch.pop('labels')
                    container.save(context)
                container = compute_api.container_update(context, container,
                                                         patch)
        return view.format_container(context, pecan.request.host_url,
                                     container)

    @base.Controller.api_version("1.1", "1.13")
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_rename)
    def rename(self, container_ident, name):
        """Rename an existing container.

        :param container_ident: UUID or Name of a container.
        :param name: a new name for this container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:rename")
        if container.name == name:
            raise exception.Conflict('The new name for the container is the '
                                     'same as the old name.')
        container.name = name
        context = pecan.request.context
        container.save(context)
        return view.format_container(context, pecan.request.host_url,
                                     container)

    @base.Controller.api_version("1.19")
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validated(schema.container_update)
    def resize_container(self, container_ident, **kwargs):
        """Resize an existing container.

        :param container_ident: UUID or name of a container.
        :param kwargs: cpu/memory to be updated.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(),
                                  "container:resize_container")
        utils.validate_container_state(container, 'resize_container')
        if 'memory' in kwargs:
            kwargs['memory'] = str(kwargs['memory'])
        if 'cpu' in kwargs:
            kwargs['cpu'] = float(kwargs['cpu'])
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        with self._resize_within_quota(context, container, kwargs,
                                       waits=False):
            compute_api.resize_container(context, container, kwargs)
        pecan.response.status = 202
        return view.format_container(context, pecan.request.host_url,
                                     container)

    def _handle_delete(self, method, remainder, request=None):
        # pecan reads a DELETE as /containers/<action>/<id>, the other
        # way round from a POST. Giving a move up is asked for at the
        # address it was asked for at.
        parts = [part for part in remainder if part]
        if len(parts) == 2 and parts[1] == 'evacuate':
            return self.evacuate, parts[:1]
        return super()._handle_delete(method, remainder, request)

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def evacuate(self, container_ident, **body):
        """Move a container off a host that lost power, or give that up.

        As for a capsule: POST starts the move or goes on with the one
        under way, DELETE gives it up, and both answer 202 and the move.
        It is made again, from its image, by a host that makes containers
        with the same program, with the addresses and the volumes it had.
        """
        moves_controller.refuse_before()
        context = pecan.request.context
        policy.enforce(context, 'container:evacuate',
                       action='container:evacuate')
        context.all_projects = True
        container = api_utils.get_resource('Container', container_ident)
        mover = move.Mover(pecan.request.compute_api)
        if pecan.request.method == 'DELETE':
            answer = mover.give_up(context, container)
        else:
            unknown = sorted(set(body) - {'host'})
            if unknown:
                raise exception.InvalidValue(_(
                    'A move is not asked for with %s') % ', '.join(unknown))
            answer = mover.take(context, container, host=body.get('host'))
        pecan.response.status = 202
        return moves_controller.format_move(answer)

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_delete)
    def delete(self, container_ident, force=False, **kwargs):
        """Delete a container.

        :param container_ident: UUID or Name of a container.
        :param force: If True, allow to force delete the container.
        """
        context = pecan.request.context
        if utils.is_all_projects(kwargs):
            policy.enforce(context, "container:delete_all_projects",
                           action="container:delete_all_projects")
            context.all_projects = True
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:delete")
        stop = kwargs.pop('stop', False)
        try:
            force = strutils.bool_from_string(force, strict=True)
            stop = strutils.bool_from_string(stop, strict=True)
        except ValueError:
            bools = ', '.join(strutils.TRUE_STRINGS + strutils.FALSE_STRINGS)
            raise exception.InvalidValue(_('Valid force or stop values '
                                           'are: %s') % bools)
        compute_api = pecan.request.compute_api
        if container.host and move.known_to_be_off(context, container.host):
            # Nothing of it runs, and its host will not say so: it is not
            # refused for the state its record was left in, which may be
            # one it would never leave, and nothing is stopped first. A
            # host that is up deletes what there is to delete.
            if not move.Mover(compute_api).delete(context, container):
                raise exception.Conflict(_(
                    'The host of the container is not available, so it '
                    'cannot be deleted now. Try again later.'))
            pecan.response.status = 204
            return
        stop_first = False
        if not force and not stop:
            utils.validate_container_state(container, 'delete')
        elif force and not stop:
            api_utils.version_check('force', '1.7')
            policy.enforce(context, "container:delete_force",
                           action="container:delete_force")
            utils.validate_container_state(container, 'delete_force')
        elif stop:
            api_utils.version_check('stop', '1.12')
            utils.validate_container_state(container,
                                           'delete_after_stop')
            stop_first = container.status == consts.RUNNING
            if stop_first:
                check_policy_on_container(container.as_dict(),
                                          "container:stop")
        try:
            if stop_first:
                LOG.debug('Calling compute.container_stop with %s '
                          'before delete', container.uuid)
                compute_api.container_stop(context, container, 10)
            container.status = consts.DELETING
            if container.host:
                compute_api.container_delete(context, container, force)
            else:
                drop_unplaced(context, container)
        except exception.ContainerHostNotUp as e:
            # The record stays and so may the container: something to
            # come back for, not a failure of this service. Only here:
            # to other requests kubezun reads a 409 as one that will
            # never do. The host's name is for the log, not the tenant.
            LOG.warning('Container not deleted: %s', e)
            raise exception.Conflict(_(
                'The host of the container is not available, so it '
                'cannot be deleted now. Try again later.'))
        pecan.response.status = 204

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def rebuild(self, container_ident, **kwargs):
        """Rebuild container.

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:rebuild")
        utils.validate_container_state(container, 'rebuild')
        if kwargs.get('image'):
            container.image = kwargs.get('image')
        if kwargs.get('image_driver'):
            utils.validate_image_driver(kwargs.get('image_driver'))
            container.image_driver = kwargs.get('image_driver')
        LOG.debug('Calling compute.container_rebuild with %s',
                  container.uuid)
        run = True if container.status == consts.RUNNING else False
        context = pecan.request.context
        container.status = consts.REBUILDING
        container.save(context)
        compute_api = pecan.request.compute_api
        compute_api.container_rebuild(context, container, run)
        pecan.response.status = 202

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def start(self, container_ident, **kwargs):
        """Start container.

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:start")
        if container.status == consts.RESTARTING:
            # Its restart policy is starting it: docker answers that it
            # is started already, and does nothing.
            pecan.response.status = 202
            return
        utils.validate_container_state(container, 'start')
        LOG.debug('Calling compute.container_start with %s',
                  container.uuid)
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        try:
            at_start_volumes.refuse_if_held(context, container)
        except exception.VolumeInUse:
            with excutils.save_and_reraise_exception():
                if container.auto_remove:
                    # It goes with a start that failed, as docker has it:
                    # the client of `docker run --rm` waits for it to be
                    # gone, and nothing else would remove it.
                    compute_api.container_delete(context, container, True)
        compute_api.container_start(context, container)
        pecan.response.status = 202

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_stop)
    def stop(self, container_ident, timeout=None, signal=None, **kwargs):
        """Stop container.

        :param container_ident: UUID or Name of a container.
        :param signal: the signal sent first, before the timeout runs out
            and the container is killed. Since 1.54; unset means the
            image's STOPSIGNAL, or SIGTERM.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:stop")
        utils.validate_container_state(container, 'stop')
        LOG.debug('Calling compute.container_stop with %s',
                  container.uuid)
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        if signal not in (None, '', 'None'):
            compute_api.container_stop(context, container, timeout,
                                       signal=signal)
        else:
            compute_api.container_stop(context, container, timeout)
        pecan.response.status = 202

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_reboot)
    def reboot(self, container_ident, timeout=None, **kwargs):
        """Reboot container.

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:reboot")
        utils.validate_container_state(container, 'reboot')
        LOG.debug('Calling compute.container_reboot with %s',
                  container.uuid)
        at_start_volumes.refuse_if_held(pecan.request.context, container)
        context = pecan.request.context
        container.status = consts.RESTARTING
        container.save(context)
        compute_api = pecan.request.compute_api
        compute_api.container_reboot(context, container, timeout)
        pecan.response.status = 202

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def pause(self, container_ident, **kwargs):
        """Pause container.

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:pause")
        utils.validate_container_state(container, 'pause')
        LOG.debug('Calling compute.container_pause with %s',
                  container.uuid)
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        compute_api.container_pause(context, container)
        pecan.response.status = 202

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def unpause(self, container_ident, **kwargs):
        """Unpause container.

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:unpause")
        utils.validate_container_state(container, 'unpause')
        LOG.debug('Calling compute.container_unpause with %s',
                  container.uuid)
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        compute_api.container_unpause(context, container)
        pecan.response.status = 202

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_logs)
    def logs(self, container_ident, stdout=True, stderr=True,
             timestamps=False, tail='all', since=None, follow=False,
             apart=None):
        """Get logs of the given container.

        :param container_ident: UUID or Name of a container.
        :param stdout: Get standard output if True.
        :param stderr: Get standard error if True.
        :param timestamps: Show timestamps.
        :param tail: Number of lines to show from the end of the logs.
                     (default: get all logs)
        :param since: Show logs since a given datetime or
                     integer epoch (in seconds).
        :param follow: Return a session that carries output written from
                       now on, rather than what has been written so far.
        :param apart: Answer [[stream, text], ...] in the order written
                      rather than one text (1.78). Left out, the answer
                      is the text it has always been.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:logs")
        utils.validate_container_state(container, 'logs')
        try:
            stdout = strutils.bool_from_string(stdout, strict=True)
            stderr = strutils.bool_from_string(stderr, strict=True)
            timestamps = strutils.bool_from_string(timestamps, strict=True)
        except ValueError:
            bools = ', '.join(strutils.TRUE_STRINGS + strutils.FALSE_STRINGS)
            raise exception.InvalidValue(_('Valid stdout, stderr and '
                                           'timestamps values are: %s')
                                         % bools)
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        following = strutils.bool_from_string(follow, strict=False)
        if apart is not None:
            api_utils.version_check('apart', '1.78')
            try:
                apart = strutils.bool_from_string(apart, strict=True)
            except ValueError:
                raise exception.InvalidValue(_(
                    'Valid apart values are: %s') % ', '.join(
                        strutils.TRUE_STRINGS + strutils.FALSE_STRINGS))
        if apart:
            if following or not (stdout and stderr):
                raise exception.InvalidValue(_(
                    'apart answers both streams of what has been written; '
                    'ask for it without follow, stdout or stderr'))
            LOG.debug('Calling compute.container_logs_apart with %s',
                      container.uuid)
            return compute_api.container_logs_apart(context, container,
                                                    timestamps, tail, since)
        if following:
            # A stream, not a body: what has been written already is what
            # this same call without follow returns, and asking for both in
            # one answer would mean holding the request open for as long as
            # the container runs.
            api_utils.version_check('logs_follow', '1.43')
            LOG.debug('Calling compute.container_logs_url with %s',
                      container.uuid)
            return compute_api.container_logs_url(context, container,
                                                  stdout, stderr)
        LOG.debug('Calling compute.container_logs with %s', container.uuid)
        return compute_api.container_logs(context, container, stdout, stderr,
                                          timestamps, tail, since)

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request,
                                     schema.query_param_execute_command)
    def execute(self, container_ident, run=True, interactive=False,
                detach=False, timeout=None, stream=False, stdin=False,
                tty=None, user=None, workdir=None, **kwargs):
        """Execute command in a running container.

        :param container_ident: UUID or Name of a container.
        :param run: If True, execute run.
        :param interactive: Keep STDIN open and allocate a
                            pseudo-TTY for interactive.
        :param timeout: Seconds to wait for the command to finish (1.57),
                        up to [api] max_execute_timeout.
        :param stream: Answer a proxy url at once; the command starts when
                       a client connects there (1.59).
        :param stdin: With stream, keep the command's stdin open (1.59).
        :param tty: With stream, run the command on a terminal (1.68).
        :param user: With stream, who to run it as (1.68).
        :param workdir: With stream, where to run it (1.68).

        The body may carry ``environment`` for a streamed command (1.68).
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:execute")
        utils.validate_container_state(container, 'execute')
        try:
            run = strutils.bool_from_string(run, strict=True)
            interactive = strutils.bool_from_string(interactive, strict=True)
            detach = strutils.bool_from_string(detach, strict=True)
        except ValueError:
            bools = ', '.join(strutils.TRUE_STRINGS + strutils.FALSE_STRINGS)
            raise exception.InvalidValue(_('Valid run, interactive or detach '
                                           'values are: %s') % bools)
        if detach and (not run or interactive):
            raise exception.InvalidValue(_(
                'detach starts a command and does not wait for it; it cannot '
                'be combined with an interactive session'))
        stream, stdin = _stream_options(stream, stdin, run, interactive,
                                        detach)
        session = _session_options(stream, tty, user, workdir)
        if timeout is not None:
            api_utils.version_check('timeout', '1.57')
            timeout = _exec_timeout(timeout, run, interactive, detach)
        if not kwargs.get('command'):
            # Also what is left of one too long for the address it comes in:
            # the web server cuts it off without a word.
            raise exception.InvalidValue(_(
                'There is no command to execute, or it is too long'))
        LOG.debug('Calling compute.container_exec with %(uuid)s command '
                  '%(command)s',
                  {'uuid': container.uuid, 'command': kwargs['command']})
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        if stream:
            return compute_api.container_exec_stream(
                context, container, kwargs['command'], stdin, timeout,
                **session)
        if detach:
            return compute_api.container_exec(context, container,
                                              kwargs['command'],
                                              run, interactive, detach=True)
        if timeout is not None:
            return api_utils.exec_reply(compute_api.container_exec(
                context, container, kwargs['command'], run, interactive,
                timeout=timeout))
        return api_utils.exec_reply(compute_api.container_exec(
            context, container, kwargs['command'], run, interactive))

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request,
                                     schema.query_param_execute_resize)
    def execute_resize(self, container_ident, exec_id, **kwargs):
        """Resize the tty session used by the exec

        :param container_ident: UUID or Name of a container.
        :param exec_id: ID of a exec.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(),
                                  "container:execute_resize")
        utils.validate_container_state(container, 'execute_resize')
        LOG.debug('Calling tty resize used by exec %s', exec_id)
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        return compute_api.container_exec_resize(
            context, container, exec_id, kwargs.get('h', None),
            kwargs.get('w', None))

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validated(schema.query_param_signal)
    def kill(self, container_ident, **kwargs):
        """Kill a running container.

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:kill")
        if container.status == consts.RESTARTING:
            # Between two runs nothing runs to be signalled. Docker's
            # kill then leaves it exited and not started again, which
            # is a stop with no time to wait.
            pecan.request.compute_api.container_stop(
                pecan.request.context, container, 0)
            pecan.response.status = 202
            return
        utils.validate_container_state(container, 'kill')
        LOG.debug('Calling compute.container_kill with %(uuid)s '
                  'signal %(signal)s',
                  {'uuid': container.uuid,
                   'signal': kwargs.get('signal')})
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        compute_api.container_kill(context, container, kwargs.get('signal'))
        pecan.response.status = 202

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def attach(self, container_ident, stream=None, logs=None):
        """Attach to a running container.

        :param container_ident: UUID or Name of a container.
        :param stream: Answer where zun-wsproxy carries the session in
                       the framing of a streamed exec, in which the input
                       can be ended and the output still read (1.67).
        :param logs: With stream, begin with what the container has
                     written so far (1.67).

        With stream, the container may be one that is not running yet
        (1.70): attached to before its start, its first words are read
        and not lost.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:attach")
        LOG.debug('Checking the status for attach with %s', container.uuid)
        if stream is not None or logs is not None:
            api_utils.version_check('stream', '1.67')
            try:
                # Left out is no, said wrongly is an error.
                stream = strutils.bool_from_string(stream or 'false',
                                                   strict=True)
                logs = strutils.bool_from_string(logs or 'false',
                                                 strict=True)
            except ValueError:
                raise exception.InvalidValue(_(
                    'Valid stream or logs values are: %s') % ', '.join(
                        strutils.TRUE_STRINGS + strutils.FALSE_STRINGS))
            if logs and not stream:
                raise exception.InvalidValue(_(
                    'logs is what a stream begins with; ask for '
                    'stream=true as well'))
        early = stream and pecan.request.version >= versions.Version(
            '', '', '', '1.70')
        utils.validate_container_state(
            container, 'attach_stream' if early else 'attach')
        # A stream carries what one made without input writes, its two
        # streams apart, and takes nothing from the client (1.78). The
        # other session is bytes each way and has no use without input.
        read_only = stream and pecan.request.version >= versions.Version(
            '', '', '', '1.78')
        if container.interactive or read_only:
            context = pecan.request.context
            compute_api = pecan.request.compute_api
            if stream:
                return compute_api.container_attach_stream(
                    context, container, logs=bool(logs))
            url = compute_api.container_attach(context, container)
            return url
        msg = _("Container doesn't support to be attached, "
                "please check the interactive set properly")
        raise exception.NoInteractiveFlag(msg=msg)

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_resize)
    def resize(self, container_ident, **kwargs):
        """Resize container.

        One that is not running yet is given the size as it starts
        (1.71).

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:resize")
        early = pecan.request.version >= versions.Version('', '', '', '1.71')
        utils.validate_container_state(
            container, 'resize_at_start' if early else 'resize')
        LOG.debug('Calling tty resize with %s ', container.uuid)
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        compute_api.container_resize(context, container, kwargs.get('h', None),
                                     kwargs.get('w', None))

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_top)
    def top(self, container_ident, ps_args=None):
        """Display the running processes inside the container.

        :param container_ident: UUID or Name of a container.
        :param ps_args: The args of the ps command.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:top")
        utils.validate_container_state(container, 'top')
        LOG.debug('Calling compute.container_top with %s', container.uuid)
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        return compute_api.container_top(context, container, ps_args)

    @base.Controller.api_version("1.1", "1.24")
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def get_archive(self, container_ident, **kwargs):
        """Retrieve a file/folder from a container

        Retrieve a file or folder from a container in the
        form of a tar archive.
        :param container_ident: UUID or Name of a container.
        """
        kwargs['encode_data'] = False
        return self._get_archive(container_ident, **kwargs)

    @base.Controller.api_version("1.25", "1.79")  # noqa
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def get_archive(self, container_ident, **kwargs):  # noqa
        """Retrieve a file/folder from a container

        Retrieve a file or folder from a container in the
        form of a tar archive.
        :param container_ident: UUID or Name of a container.
        """
        kwargs['encode_data'] = True
        return self._get_archive(container_ident, **kwargs)

    @base.Controller.api_version("1.80")  # noqa
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def get_archive(self, container_ident, **kwargs):  # noqa
        """Retrieve a file/folder from a container

        :param container_ident: UUID or Name of a container.
        :param stat_only: only what is at the path, and none of it.
        """
        kwargs['encode_data'] = True
        try:
            kwargs['stat_only'] = strutils.bool_from_string(
                kwargs.get('stat_only', False), strict=True)
        except ValueError as exc:
            raise exception.InvalidValue(str(exc))
        return self._get_archive(container_ident, **kwargs)

    def _get_archive(self, container_ident, **kwargs):
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:get_archive")
        utils.validate_container_state(container, 'get_archive')
        LOG.debug('Calling compute.container_get_archive with %(uuid)s '
                  'path %(path)s',
                  {'uuid': container.uuid, 'path': kwargs['path']})
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        extra = {'stat_only': True} if kwargs.get('stat_only') is True else {}
        data, stat = compute_api.container_get_archive(
            context, container, kwargs['path'], kwargs['encode_data'],
            **extra)
        return {"data": data, "stat": stat}

    @base.Controller.api_version("1.1", "1.24")
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def put_archive(self, container_ident, **kwargs):
        """Insert a file/folder to container.

        Insert a file or folder to an existing container using
        a tar archive as source.
        :param container_ident: UUID or Name of a container.
        """
        kwargs['decode_data'] = False
        self._put_archive(container_ident, **kwargs)

    @base.Controller.api_version("1.25")  # noqa
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def put_archive(self, container_ident, **kwargs):  # noqa
        """Insert a file/folder to container.

        Insert a file or folder to an existing container using
        a tar archive as source.
        :param container_ident: UUID or Name of a container.
        """
        kwargs['decode_data'] = True
        self._put_archive(container_ident, **kwargs)

    def _put_archive(self, container_ident, **kwargs):
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:put_archive")
        utils.validate_container_state(container, 'put_archive')
        LOG.debug('Calling compute.container_put_archive with %(uuid)s '
                  'path %(path)s',
                  {'uuid': container.uuid, 'path': kwargs['path']})
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        # 1.54: docker's copyUIDGID (`cp -a`, the files owned by the
        # container's user) and noOverwriteDirNonDir. Sent on only when
        # asked for, so a compute node that predates them is not handed
        # an argument it does not take.
        options = {}
        for key in ('copy_uidgid', 'no_overwrite_dir_non_dir'):
            if kwargs.get(key) in (None, ''):
                continue
            try:
                value = strutils.bool_from_string(kwargs[key], strict=True)
            except ValueError:
                raise exception.InvalidValue(
                    _('%s must be a boolean') % key)
            if value:
                options[key] = True
        if options:
            compute_api.container_put_archive(
                context, container, kwargs['path'], kwargs['data'],
                kwargs['decode_data'], options=options)
            return
        compute_api.container_put_archive(
            context, container, kwargs['path'], kwargs['data'],
            kwargs['decode_data'])

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_stats)
    def stats(self, container_ident, **kwargs):
        """Display stats snapshot of the container.

        :param container_ident: UUID or Name of a container.
        :param raw: return the counters themselves rather than figures
            worked out from them. Since 1.48.
        :param interval: with raw, read twice this many seconds apart
            (1-5) and return both readings. Since 1.55; without it the
            counters are one reading.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:stats")
        utils.validate_container_state(container, 'stats')
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        interval = kwargs.get('interval')
        if interval is not None:
            api_utils.version_check('interval', '1.55')
        if strutils.bool_from_string(kwargs.get('raw', False), strict=False):
            api_utils.version_check('raw', '1.48')
            return _raw_stats(context, container, int(interval or 0))
        if interval is not None:
            raise exception.InvalidValue(_('interval is only for raw stats'))
        LOG.debug('Calling compute.container_stats with %s', container.uuid)
        return compute_api.container_stats(context, container)

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.query_param_commit)
    def commit(self, container_ident, **kwargs):
        """Create a new image from a container's changes.

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(), "container:commit")
        utils.validate_container_state(container, 'commit')
        LOG.debug('Calling compute.container_commit %s ', container.uuid)
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        pecan.response.status = 202
        options = _commit_options(kwargs)
        if options:
            return compute_api.container_commit(
                context, container, kwargs.get('repository', None),
                kwargs.get('tag', None), options=options)
        return compute_api.container_commit(context, container,
                                            kwargs.get('repository', None),
                                            kwargs.get('tag', None))

    @staticmethod
    def _refuse_hotplug_on_a_vm(container, verb):
        """Refuse to change a running sandbox's networks, before dispatching.

        Under a VM runtime the container's interfaces belong to the
        guest and are fixed when its sandbox boots. The compute node
        refuses, but it does so after this call has already been
        accepted -- the attach runs detached -- so the caller is told
        the request succeeded and nothing ever contradicts it.
        Measured in production: the container kept the one interface
        and the one address it had, while the API said ok and inspect
        showed the network attached.

        Said here instead, where an answer still reaches the caller.
        Stopped, the request works -- the address is applied when the
        sandbox next boots -- so the refusal names that.
        """
        runtime = container.runtime
        if container.status != consts.RUNNING or not runtime:
            return
        if runtime == 'runc':
            return
        raise exception.Invalid(_(
            "Cannot %(verb)s a network on container '%(container)s' while "
            "it is running: it runs under the %(runtime)s runtime, whose "
            "interfaces are fixed when its sandbox boots. Stop the "
            "container, %(verb)s the network, and start it again.")
            % {'verb': verb, 'container': container.uuid,
               'runtime': runtime})

    @base.Controller.api_version("1.6")
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.network_detach)
    def network_detach(self, container_ident, **kwargs):
        """Detach a network from the container.

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(),
                                  "container:network_detach")
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        neutron_api = neutron.NeutronAPI(context)
        if kwargs.get('port'):
            port = neutron_api.get_neutron_port(kwargs['port'])
            net_id = port['network_id']
            if (net_id not in container.addresses or
                    port['id'] not in [a['port']
                                       for a in container.addresses[net_id]]):
                raise exception.Invalid(_(
                    "Port '%(port)s' is not attached to container "
                    "'%(container)s'.") %
                    {"port": kwargs.get('port'),
                     "container": container_ident})
        else:
            network = neutron_api.get_neutron_network(kwargs.get('network'))
            net_id = network['id']
            if net_id not in container.addresses:
                raise exception.Invalid(_(
                    "Network '%(network)s' is not attached to container "
                    "'%(container)s'.") %
                    {"network": kwargs.get('network'),
                     "container": container_ident})
        self._refuse_hotplug_on_a_vm(container, 'detach')
        compute_api.network_detach(context, container, net_id)
        pecan.response.status = 202

    @base.Controller.api_version("1.8")
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    @validation.validate_query_param(pecan.request, schema.network_attach)
    @validation.validated(schema.network_attach)
    def network_attach(self, container_ident, **kwargs):
        """Attach a network to the container.

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        check_policy_on_container(container.as_dict(),
                                  "container:network_attach")
        context = pecan.request.context
        compute_api = pecan.request.compute_api
        requested_networks = utils.build_requested_networks(context, [kwargs])
        if requested_networks[0]['network'] in container.addresses:
            if kwargs.get('port'):
                raise exception.Invalid(_(
                    "Cannot attach port '%(port)s' to container "
                    "'%(container)s' because another port on the "
                    "same network is already attached to this container.") %
                    {"port": kwargs.get('port'),
                     "container": container_ident})
            else:
                raise exception.Invalid(_(
                    "Network '%(network)s' is already connected to "
                    "container '%(container)s'.") %
                    {"network": kwargs.get('network'),
                     "container": container_ident})
        self._refuse_hotplug_on_a_vm(container, 'attach')
        compute_api.network_attach(context, container, requested_networks[0])

    @base.Controller.api_version("1.13", "1.17")
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def network_list(self, container_ident):
        """Retrieve a list of networks of the container.

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        container_networks = self._get_container_networks_legacy(container)
        return {'networks': container_networks}

    def _get_container_networks_legacy(self, container):
        container_networks = []
        for net_id, net_infos in container.addresses.items():
            for net_info in net_infos:
                container_networks.append({
                    'net_id': net_id,
                    'subnet_id': net_info.get("subnet_id"),
                    'port_id': net_info.get("port"),
                    'version': net_info.get("version"),
                    'ip_address': net_info.get("addr")
                })
        return container_networks

    @base.Controller.api_version("1.18")  # noqa
    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def network_list(self, container_ident):  # noqa
        """Retrieve a list of networks of the container.

        :param container_ident: UUID or Name of a container.
        """
        container = api_utils.get_resource('Container', container_ident)
        container_networks = self._get_container_networks(container)
        return {'networks': container_networks}

    def _get_container_networks(self, container):
        container_networks = []
        for net_id, net_infos in container.addresses.items():
            addresses = {}
            for net_info in net_infos:
                port_id = net_info["port"]
                addresses.setdefault(port_id, [])
                addresses[port_id].append({
                    'subnet_id': net_info.get("subnet_id"),
                    'version': net_info.get("version"),
                    'ip_address': net_info.get("addr")
                })
            for port_id, fixed_ips in addresses.items():
                container_networks.append({
                    'net_id': net_id,
                    'port_id': port_id,
                    'fixed_ips': fixed_ips,
                })
        return container_networks
