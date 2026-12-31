# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# It's based on oslo.i18n usage in OpenStack Keystone project and
# recommendations from
# https://docs.openstack.org/oslo.i18n/latest/user/usage.html

"""Utilities and helper functions."""
import base64
import binascii
import contextlib
import eventlet
import functools
import inspect
import math
import mimetypes
import threading

import futurist
from neutron_lib import constants as n_const
from oslo_concurrency import lockutils
from oslo_concurrency import processutils
from oslo_context import context as common_context
from oslo_log import log as logging
from oslo_utils import excutils
from oslo_utils import strutils
import pecan

from zun.api import utils as api_utils
from zun.common import clients
from zun.common import consts
from zun.common.docker_image import reference as docker_image
from zun.common import exception
from zun.common.i18n import _
from zun.common import privileged
import zun.conf
from zun import monkey_patch
from zun.network import neutron
from zun import objects

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)
NETWORK_ATTACH_EXTERNAL = 'network:attach_external_network'

synchronized = lockutils.synchronized_with_prefix(consts.NAME_PREFIX)

VALID_STATES = {
    'commit': [consts.RUNNING, consts.STOPPED, consts.PAUSED],
    'delete': [consts.CREATED, consts.ERROR, consts.STOPPED, consts.DELETED,
               consts.DEAD],
    'delete_force': [consts.CREATED, consts.CREATING, consts.ERROR,
                     consts.RUNNING, consts.STOPPED, consts.UNKNOWN,
                     consts.DELETED, consts.DEAD, consts.RESTARTING,
                     consts.REBUILDING, consts.DELETING],
    # CREATING is here because it is the state that most needs removing
    # and was the only one left out. A create whose reply never came
    # leaves a container in it with no host, and this endpoint calls the
    # compute node only when there is one -- so for that container the
    # delete is a record to drop and nothing else. Left out, the owner
    # could not remove it by any means: the wider delete_force covers the
    # state but is admin-only, so the tenant was told no by both, and the
    # name stayed taken for good.
    'delete_after_stop': [consts.RUNNING, consts.CREATED, consts.CREATING,
                          consts.ERROR, consts.STOPPED, consts.DELETED,
                          consts.DEAD],
    'start': [consts.CREATED, consts.STOPPED, consts.ERROR],
    # One between two runs too: a container its restart policy keeps
    # starting is in Restarting most of the time, and stopping it is
    # how that is ended.
    'stop': [consts.RUNNING, consts.RESTARTING],
    'reboot': [consts.CREATED, consts.RUNNING, consts.STOPPED, consts.ERROR],
    'rebuild': [consts.CREATED, consts.RUNNING, consts.STOPPED, consts.ERROR],
    'pause': [consts.RUNNING],
    'unpause': [consts.PAUSED],
    'kill': [consts.RUNNING],
    'execute': [consts.RUNNING],
    'execute_resize': [consts.RUNNING],
    'update': [consts.CREATED, consts.RUNNING, consts.STOPPED, consts.PAUSED],
    'attach': [consts.RUNNING],
    # As a stream (1.70): the runtime takes an attach to a container
    # that is about to be started, as docker's own client makes it.
    'attach_stream': [consts.CREATED, consts.RUNNING, consts.STOPPED],
    'resize': [consts.RUNNING],
    # Of one about to be started (1.71): set as it starts.
    'resize_at_start': [consts.CREATED, consts.STOPPED, consts.RUNNING],
    'top': [consts.RUNNING],
    'get_archive': [consts.CREATED, consts.PAUSED, consts.RUNNING,
                    consts.STOPPED],
    'put_archive': [consts.CREATED, consts.PAUSED, consts.RUNNING,
                    consts.STOPPED],
    # Between two restarts too: what a container that keeps coming back
    # last wrote is what its owner is looking for.
    'logs': [consts.CREATED, consts.ERROR, consts.PAUSED, consts.RUNNING,
             consts.STOPPED, consts.UNKNOWN, consts.RESTARTING],
    'stats': [consts.RUNNING],
    'add_security_group': [consts.CREATED, consts.RUNNING, consts.STOPPED,
                           consts.PAUSED],
    'remove_security_group': [consts.CREATED, consts.RUNNING, consts.STOPPED,
                              consts.PAUSED],
    'resize_container': [consts.CREATED, consts.RUNNING, consts.STOPPED,
                         consts.PAUSED]
}

VALID_CONTAINER_FILED = {
    'name': 'name',
    'image': 'image',
    'command': 'command',
    'args': 'args',
    'resources': 'resources',
    'ports': 'ports',
    'volumeMounts': 'volumeMounts',
    'env': 'environment',
    'workDir': 'workdir',
    'imagePullPolicy': 'image_pull_policy',
    'tty': 'tty',
    'stdin': 'interactive',
}

VALID_CAPSULE_FIELD = {
    'restartPolicy': 'restart_policy',
}

VALID_CAPSULE_RESTART_POLICY = {
    'Never': 'no',
    'Always': 'always',
    'OnFailure': 'on-failure',
}


#: What a container between two runs of its restart policy is not
#: asked like a stopped one. Removing it takes a stop, as docker has it
#: ("stop the container before removing or force remove"); a start is
#: answered where it is asked, the next run being on its way.
NOT_AS_STOPPED = ('delete', 'start')


def validate_container_state(container, action):
    status = container.status
    if status == consts.RESTARTING and action not in NOT_AS_STOPPED:
        # It has exited, and is asked what a stopped one is: when the
        # CRI driver began to say Restarting where it had said Stopped,
        # `docker rm -f` of a container that kept failing was refused.
        status = consts.STOPPED if consts.STOPPED in VALID_STATES[
            action] else status
    if status not in VALID_STATES[action]:
        raise exception.InvalidStateException(
            id=container.uuid,
            action=action,
            actual_state=container.status)


def validate_image_driver(image_driver):
    if image_driver not in CONF.image_driver_list:
        detail = _("Invalid input for image_driver, "
                   "it should be within the image drivers list")
        raise exception.ValidationError(detail=detail)


def safe_rstrip(value, chars=None):
    """Removes trailing characters from a string if that does not make it empty

    :param value: A string value that will be stripped.
    :param chars: Characters to remove.
    :return: Stripped value.

    """
    if not isinstance(value, str):
        LOG.warning(
            "Failed to remove trailing character. Returning original object. "
            "Supplied object is not a string: %s.", value)
        return value

    return value.rstrip(chars) or value


def _do_allow_certain_content_types(func, content_types_list):
    # Allows you to bypass pecan's content-type restrictions
    cfg = pecan.util._cfg(func)
    cfg.setdefault('content_types', {})
    cfg['content_types'].update((value, '')
                                for value in content_types_list)
    return func


def allow_certain_content_types(*content_types_list):
    def _wrapper(func):
        return _do_allow_certain_content_types(func, content_types_list)
    return _wrapper


def allow_all_content_types(f):
    return _do_allow_certain_content_types(f, mimetypes.types_map.values())


def parse_image_name(image, driver=None, registry=None):
    image_parts = docker_image.Reference.parse(image)

    image_repo = image_parts['name']
    if driver is None:
        driver = CONF.default_image_driver
    if driver == 'glance':
        image_tag = ''
        return image_repo, image_tag

    # A digest names the exact image and outranks a tag given with it.
    # It travels in the tag's place: the docker API takes a digest there,
    # and image_reference() joins it back with '@' rather than ':'.
    image_tag = 'latest'
    if image_parts['digest']:
        image_tag = image_parts['digest']
    elif image_parts['tag']:
        image_tag = image_parts['tag']

    domain, _ = image_parts.split_hostname()
    if not domain:
        if registry:
            image_repo = '%s/%s' % (registry.domain, image_repo)
        elif CONF.docker.default_registry:
            image_repo = '%s/%s' % (CONF.docker.default_registry, image_repo)

    return image_repo, image_tag


# Where Docker Hub is spoken to, and the names it goes by.
_DOCKER_HUB = 'registry-1.docker.io'
_DOCKER_HUB_NAMES = ('docker.io', 'index.docker.io', _DOCKER_HUB)


def registry_host(domain):
    """The host, and port, a registry's domain names, however written."""
    host = (domain or '').strip().lower()
    host = host.split('://', 1)[-1].split('/', 1)[0]
    return _DOCKER_HUB if host in _DOCKER_HUB_NAMES else host


def image_registry_host(image):
    """The host an image is pulled from, by docker's rule for its name."""
    head, slash, _rest = (image or '').partition('/')
    if slash and ('.' in head or ':' in head or head == 'localhost'):
        return registry_host(head)
    return _DOCKER_HUB


def image_reference(repo, tag):
    """The one reference a repo and tag from parse_image_name stand for."""
    if not tag:
        return repo
    # A tag cannot contain ':' and a digest always does.
    return '%s%s%s' % (repo, '@' if ':' in tag else ':', tag)


_executor = None
_executor_lock = threading.Lock()


def _get_executor():
    """The process's pool for spawn_n, made on first use.

    On first use and not at import: zun-compute's service runs in a
    process forked from the launcher, and a pool's threads do not survive
    a fork.
    """
    global _executor
    if _executor is None:
        with _executor_lock:
            if _executor is None:
                _executor = futurist.ThreadPoolExecutor(
                    max_workers=CONF.compute.thread_pool_size)
    return _executor


def spawn_n(func, *args, **kwargs):
    """Run func in the background and do not wait for it.

    Under eventlet that is a green thread of its own; on native threads
    it is a thread of a pool of [compute]thread_pool_size, and once all
    of them are busy the call waits in the pool's queue for one.

    This utility exists so that it can be stubbed for testing without
    interfering with the service spawns.

    It will also grab the context from the threadlocal store and add it to
    the store on the new thread.  This allows for continuity in logging the
    context when using this method to spawn a new thread.
    """
    _context = common_context.get_current()
    threaded = monkey_patch.concurrency_mode_threading()

    @functools.wraps(func)
    def context_wrapper(*args, **kwargs):
        # NOTE: If update_store is not called after spawn_n it won't be
        # available for the logger to pull from threadlocal storage.
        if _context is not None:
            _context.update_store()
        if not threaded:
            func(*args, **kwargs)
            return
        try:
            func(*args, **kwargs)
        except Exception as e:
            # eventlet's hub prints what a green thread raises; a pool
            # keeps it in a future nobody reads, so say it here.
            say_what_a_task_raised(func, e)
        finally:
            # A green thread died with its task; a pool thread goes on to
            # the next one, which would log under this one's request id.
            common_context._request_store.context = None

    if not threaded:
        eventlet.spawn_n(context_wrapper, *args, **kwargs)
        return
    executor = _get_executor()
    if _executor_is_full(executor):
        LOG.warning('All %d threads of the container operation pool are '
                    'busy, so %s waits for one. If this keeps happening, '
                    'operations are stuck or [compute]thread_pool_size is '
                    'too small for this node.', executor._max_workers,
                    getattr(func, '__qualname__', func))
    executor.submit(context_wrapper, *args, **kwargs)


def spawn_worker(func, *args, **kwargs):
    """Run func on a thread of its own, outside the operation pool.

    For work that takes as long as a tenant's container does: a capsule
    running its init containers, like kubelet's per-pod worker. Each of those
    would hold a thread of the pool for as long as it ran, so a tenant could
    stop a node's every other operation with a few capsules. These are
    bounded by what placement lets the node hold instead.
    """
    _context = common_context.get_current()
    if not monkey_patch.concurrency_mode_threading():
        eventlet.spawn_n(func, *args, **kwargs)
        return

    @functools.wraps(func)
    def context_wrapper():
        if _context is not None:
            _context.update_store()
        try:
            func(*args, **kwargs)
        except Exception as e:
            say_what_a_task_raised(func, e)

    threading.Thread(target=context_wrapper, daemon=True).start()


def _executor_is_full(executor):
    # futurist keeps no public count of idle workers; nova reads the same.
    with executor._shutdown_lock:
        idle = any(w.idle for w in executor._workers)
        return not idle and len(executor._workers) >= executor._max_workers


def translate_exception(function):
    """Wraps a method to catch exceptions.

    If the exception is not an instance of ZunException,
    translate it into one.
    """

    @functools.wraps(function)
    def decorated_function(self, context, *args, **kwargs):
        try:
            return function(self, context, *args, **kwargs)
        except Exception as e:
            if not isinstance(e, exception.ZunException):
                LOG.exception("Unexpected error: %s", str(e))
                e = exception.ZunException("Unexpected error: %s"
                                           % str(e))
                raise e
            raise

    return decorated_function


def check_container_id(function):
    """Check container_id property of given container instance."""

    @functools.wraps(function)
    def decorated_function(*args, **kwargs):
        container = args[2]
        if getattr(container, 'container_id', None) is None:
            msg = _("Cannot operate an uncreated container.")
            raise exception.Invalid(message=msg)
        return function(*args, **kwargs)

    return decorated_function


def get_image_pull_policy(image_pull_policy, image_tag):
    if not image_pull_policy:
        image_pull_policy = 'always'
    return image_pull_policy


def should_pull_image(image_pull_policy, present):
    if image_pull_policy == 'never':
        return False
    if (image_pull_policy == 'always' or
            (image_pull_policy == 'ifnotpresent' and not present)):
        return True
    return False


def get_floating_cpu_set():
    """Parse floating_cpu_set config.

    :returns: a set of pcpu ids can be used by containers
    """

    if not CONF.floating_cpu_set:
        return None

    cpuset_ids = parse_floating_cpu(CONF.floating_cpu_set)
    if not cpuset_ids:
        raise exception.Invalid(_("No CPUs available after parsing %r") %
                                CONF.floating_cpu_set)
    return cpuset_ids


def parse_floating_cpu(spec):
    """Parse a CPU set specification.

    Each element in the list is either a single CPU number, a range of
    CPU numbers.

    :param spec: cpu set string eg "1-4,6"
    :returns: a set of CPU indexes

    """

    cpuset_ids = set()
    for rule in spec.split(','):
        range_part = rule.strip().split("-", 1)
        if len(range_part) > 1:
            try:
                start, end = [int(p.strip()) for p in range_part]
            except ValueError:
                raise exception.Invalid()
            if start < end:
                cpuset_ids |= set(range(start, end + 1))
            else:
                raise exception.Invalid()
        else:
            try:
                cpuset_ids.add(int(rule))
            except ValueError:
                raise exception.Invalid()

    return cpuset_ids


def get_security_group_ids(context, security_groups, project_id=None,
                           **kwargs):
    """The ids of the named (or id-given) groups of a container's project.

    project_id is the project of the container the groups are for. It is
    not always the caller's: an admin rebuilding a tenant's container used
    to search the admin project and fail with "not found" for the tenant's
    own groups. The search runs with the caller's credentials either way,
    so nobody is shown a group they could not already list.
    """
    if security_groups is None:
        return None
    if not security_groups:
        # ⚠️ Asked for no groups, which is not the same as not asking. Neutron
        # gives the project's default group to a port that names none, so
        # collapsing an explicit empty list into None turns "this must reach
        # nothing" into "this may reach everything".
        return []
    else:
        neutron = clients.OpenStackClients(context).neutron()
        search_opts = {'tenant_id': project_id or context.project_id}
        security_groups_list = neutron.list_security_groups(
            **search_opts).get('security_groups', [])
        security_group_ids = [item['id'] for item in security_groups_list
                              if item['name'] in security_groups
                              or item['id'] in security_groups]
        if len(security_group_ids) >= len(security_groups):
            return security_group_ids
        else:
            raise exception.ZunException(_(
                "Any of the security group in %s is not found ") %
                security_groups)


def custom_execute(*cmd, **kwargs):
    try:
        return processutils.execute(*cmd, **kwargs)
    except processutils.ProcessExecutionError as e:
        sanitized_cmd = strutils.mask_password(' '.join(cmd))
        raise exception.CommandError(cmd=sanitized_cmd,
                                     error=str(e))


def get_root_helper():
    return 'sudo zun-rootwrap %s' % CONF.rootwrap_config


@privileged.default.entrypoint
def execute_root(*cmd, **kwargs):
    # NOTE(kiennt): Set run_as_root=False because if it is set to True, the
    #               command is prefixed by the command specified in the
    #               root_helper kwargs [1]. But we use oslo.privsep instead
    #               of rootwrap so set run_as_root=False.
    # [1] https://github.com/openstack/oslo.concurrency/blob/master/oslo_concurrency/processutils.py#L218 # noqa
    return custom_execute(*cmd, shell=False, run_as_root=False, **kwargs)


def execute(*cmd, **kwargs):
    run_as_root = kwargs.pop('run_as_root', False)
    # NOTE(kiennt): Root_helper is unnecessary when use privsep,
    #               therefore pop it!
    kwargs.pop('root_helper', None)
    if run_as_root:
        return execute_root(*cmd, **kwargs)
    else:
        return custom_execute(*cmd, **kwargs)


def capsule_get_container_spec(spec_field):
    containers_spec = spec_field.get('containers')
    containers_num = len(containers_spec)
    if containers_num == 0:
        raise exception.InvalidCapsuleTemplate("Capsule need to have one "
                                               "container at least")

    for i in range(0, containers_num):
        container_spec = containers_spec[i]
        if 'image' not in container_spec.keys():
            raise exception.InvalidCapsuleTemplate("Container "
                                                   "image is needed")
        # Remap the Capsule's container fields to native Zun container fields.
        for key in list(container_spec.keys()):
            if key in VALID_CONTAINER_FILED:
                container_spec[VALID_CONTAINER_FILED[key]] = \
                    container_spec.pop(key)

    init_containers_spec = spec_field.get('initContainers')
    if init_containers_spec is not None:
        for i in range(0, len(init_containers_spec)):
            container_spec = init_containers_spec[i]
            if 'image' not in container_spec.keys():
                raise exception.InvalidCapsuleTemplate("Container "
                                                       "image is needed")
            # Remap the Capsule's container fields to native Zun
            # container fields.
            for key in list(container_spec.keys()):
                if key in VALID_CONTAINER_FILED:
                    container_spec[VALID_CONTAINER_FILED[key]] = \
                        container_spec.pop(key)
    else:
        init_containers_spec = []

    return containers_spec, init_containers_spec


def capsule_get_volume_spec(spec_field):
    volumes_spec = spec_field.get('volumes')
    if not volumes_spec:
        return []
    volumes_num = len(volumes_spec)

    for i in range(volumes_num):
        volume_name = volumes_spec[i].get('name')
        if volume_name is None:
            raise exception.InvalidCapsuleTemplate("Volume name "
                                                   "is needed")
        if volumes_spec[i].get('cinder'):
            cinder_spec = volumes_spec[i].get('cinder')
            volume_uuid = cinder_spec.get('volumeID')
            volume_size = cinder_spec.get('size')
            if not volume_uuid:
                if volume_size is None:
                    raise exception.InvalidCapsuleTemplate("Volume size "
                                                           "is needed")
            elif volume_uuid and volume_size:
                raise exception.InvalidCapsuleTemplate("Volume size and uuid "
                                                       "could not be set at "
                                                       "the same time")
        elif volumes_spec[i].get('file'):
            # A file carried with the capsule; its content is the whole spec,
            # so there is nothing further to check here.
            pass
        elif 'nfs' in volumes_spec[i]:
            if not volumes_spec[i]['nfs'].get('export'):
                raise exception.InvalidCapsuleTemplate("An nfs volume needs "
                                                       "an export")
        elif 'emptyDir' in volumes_spec[i]:
            # Scratch space made on whichever node the capsule lands on. It
            # names nothing and carries nothing, so an empty object is the
            # whole valid spec -- which is why this tests for the key rather
            # than for a truthy value.
            pass
        else:
            raise exception.InvalidCapsuleTemplate("A capsule volume needs a "
                                                   "cinder, file, emptyDir or nfs "
                                                   "source")

    return volumes_spec


def is_all_projects(search_opts):
    all_projects = search_opts.get('all_projects')
    if all_projects:
        try:
            all_projects = strutils.bool_from_string(all_projects, True)
        except ValueError:
            bools = ', '.join(strutils.TRUE_STRINGS + strutils.FALSE_STRINGS)
            raise exception.InvalidValue(_('Valid all_projects values are: %s')
                                         % bools)
    else:
        all_projects = False
    return all_projects


def get_registry(registry_id):
    registry = api_utils.get_resource('Registry', registry_id)
    if not registry:
        raise exception.RegistryNotFound(registry=registry_id)

    return registry


def check_for_restart_policy(container_dict):
    """Check for restart policy input

    :param container_dict: a container within the request body.
    """
    restart_policy = container_dict.get('restart_policy')
    if not restart_policy:
        return

    name = restart_policy.get('Name')
    num = restart_policy.setdefault('MaximumRetryCount', '0')
    count = int(num)
    if name in ['unless-stopped', 'always']:
        if count != 0:
            msg = _("maximum retry count not valid with restart "
                    "policy of %s") % name
            raise exception.InvalidValue(msg)
    elif name in ['no']:
        container_dict.get('restart_policy')['MaximumRetryCount'] = '0'


def build_exposed_ports(ports):

    def validate_protocol(protocol):
        if protocol not in ('tcp', 'udp'):
            raise exception.InvalidValue(_(
                "value %s is an invalid protocol") % protocol)

    def validate_port(port):
        try:
            int(port)
        except ValueError:
            msg = _("value %s is invalid as publish port.") % port
            raise exception.InvalidValue(msg)

    exposed_ports = {}
    for key, value in ports.items():
        try:
            port, protocol = key.split('/')
        except ValueError:
            port, protocol = key, 'tcp'

        validate_protocol(protocol)
        validate_port(port)

        key = '/'.join([port, protocol])
        exposed_ports[key] = value

    return exposed_ports


def build_requested_networks(context, nets):
    """Build requested networks by calling neutron client

    :param nets: The special network uuid when create container
                 if none, will call neutron to create new network.
    :returns: available network and ports
    """
    neutron_api = neutron.NeutronAPI(context)
    requested_networks = []
    for net in nets:
        if net.get('port'):
            port = neutron_api.get_neutron_port(net['port'])
            neutron_api.ensure_neutron_port_usable(port)
            network = neutron_api.get_neutron_network(port['network_id'])
            requested_networks.append({'network': port['network_id'],
                                       'port': port['id'],
                                       'router:external':
                                           network.get('router:external'),
                                       'shared': network.get('shared'),
                                       'fixed_ip': '',
                                       'preserve_on_delete': True})
        elif net.get('network'):
            network = neutron_api.get_neutron_network(net['network'])
            requested_networks.append({'network': network['id'],
                                       'port': '',
                                       'router:external':
                                           network.get('router:external'),
                                       'shared': network.get('shared'),
                                       'fixed_ip':
                                           net.get('fixed_ip') or
                                           net.get('v4-fixed-ip', '') or
                                           net.get('v6-fixed-ip', ''),
                                       'preserve_on_delete': False})
    if not requested_networks:
        # Find an available neutron net and create docker network by
        # wrapping the neutron net.
        network = neutron_api.get_available_network()
        requested_networks.append({'network': network['id'],
                                   'port': '',
                                   'router:external':
                                       network.get('router:external'),
                                   'shared': network.get('shared'),
                                   'fixed_ip': '',
                                   'preserve_on_delete': False})

    check_external_network_attach(context, requested_networks)
    return requested_networks


def check_external_network_attach(context, nets):
    """Check if attaching to external network is permitted."""
    if not context.can(NETWORK_ATTACH_EXTERNAL,
                       fatal=False):
        for net in nets:
            if net.get('router:external') and not net.get('shared'):
                raise exception.ExternalNetworkAttachForbidden(
                    network_uuid=net['network'])


class EventReporter(object):
    """Context manager to report container action events."""

    def __init__(self, context, event_name, *container_uuids):
        self.context = context
        self.event_name = event_name
        self.container_uuids = container_uuids

    def __enter__(self):
        for uuid in self.container_uuids:
            objects.ContainerActionEvent.event_start(
                self.context, uuid, self.event_name, want_result=False)

        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        for uuid in self.container_uuids:
            objects.ContainerActionEvent.event_finish(
                self.context, uuid, self.event_name, exc_val=exc_val,
                exc_tb=exc_tb, want_result=False)
        return False


class FinishAction(object):
    """Context manager to finish container actions."""

    def __init__(self, context, action_name, *container_uuids):
        self.context = context
        self.action_name = action_name
        self.container_uuids = container_uuids

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        for uuid in self.container_uuids:
            objects.ContainerAction.action_finish(
                self.context, uuid, self.action_name, exc_val=exc_val,
                exc_tb=exc_tb, want_result=False)
        return False


def get_wrapped_function(function):
    """Get the method at the bottom of a stack of decorators."""
    if not hasattr(function, '__closure__') or not function.__closure__:
        return function

    def _get_wrapped_function(function):
        if not hasattr(function, '__closure__') or not function.__closure__:
            return None

        for closure in function.__closure__:
            func = closure.cell_contents

            deeper_func = _get_wrapped_function(func)
            if deeper_func:
                return deeper_func
            elif hasattr(closure.cell_contents, '__call__'):
                return closure.cell_contents

        return function

    return _get_wrapped_function(function)


def wrap_container_event(prefix, finish_action=None):
    """Warps a method to log the event taken on the container, and result.

    This decorator wraps a method to log the start and result of an event, as
    part of an action taken on a container.
    """
    def helper(function):

        @functools.wraps(function)
        def decorated_function(self, context, *args, **kwargs):
            wrapped_func = get_wrapped_function(function)
            keyed_args = inspect.getcallargs(wrapped_func, self, context,
                                             *args, **kwargs)
            container_uuid = keyed_args['container'].uuid
            event_name = '{0}_{1}'.format(prefix, function.__name__)

            if finish_action is not None:
                with FinishAction(
                    context, finish_action, container_uuid
                ), EventReporter(
                    context, event_name, container_uuid
                ):
                    return function(self, context, *args, **kwargs)
            else:
                with EventReporter(context, event_name, container_uuid):
                    return function(self, context, *args, **kwargs)
        return decorated_function
    return helper


def _of_the_asking(error):
    # Imported here: the reasons are the compute service's.
    from zun.compute import reasons
    return reasons.of_the_asking(error)


def say_what_a_task_raised(func, error):
    """Log what ended a task nobody waits for.

    With its stack, unless it is of what was asked for -- a user its image
    has not -- which the caller is told and the node is not at fault for.
    """
    name = getattr(func, '__qualname__', func)
    if _of_the_asking(error):
        LOG.info('Background task %(task)s was refused: %(why)s',
                 {'task': name, 'why': error})
    else:
        LOG.exception('Unhandled error in background task %s', name)


def wrap_exception():
    def helper(function):

        @functools.wraps(function)
        def decorated_function(self, context, container, *args, **kwargs):
            try:
                return function(self, context, container, *args, **kwargs)
            except exception.DockerError as e:
                with excutils.save_and_reraise_exception(reraise=False):
                    LOG.error("Error occurred while calling Docker API: %s",
                              str(e))
            except Exception as e:
                with excutils.save_and_reraise_exception(reraise=False):
                    if _of_the_asking(e):
                        LOG.info("The operation was refused: %s", str(e))
                    else:
                        LOG.exception("Unexpected exception: %s", str(e))
        return decorated_function
    return helper


def is_close(x, y, rel_tol=1e-06, abs_tol=0.0):
    return abs(x - y) <= max(rel_tol * max(abs(x), abs(y)), abs_tol)


def is_less_than(x, y):
    if isinstance(x, int) and isinstance(y, int):
        return x < y
    if isinstance(x, float) or isinstance(y, float):
        return False if (x - y) >= 0 or is_close(x, y) else True


def encode_file_data(data):
    if isinstance(data, str):
        data = data.encode('utf-8')
    return base64.b64encode(data).decode('utf-8')


def decode_file_data(data):
    # Py3 raises binascii.Error instead of TypeError as in Py27
    try:
        return base64.b64decode(data)
    except (TypeError, binascii.Error):
        raise exception.Base64Exception()


def strtime(at):
    return at.strftime("%Y-%m-%dT%H:%M:%S.%f")


@contextlib.contextmanager
def nested_contexts(*contexts):
    with contextlib.ExitStack() as stack:
        yield [stack.enter_context(c) for c in contexts]


def convert_mb_to_ceil_gb(mb_value):
    gb_int = 0
    if mb_value:
        gb_float = mb_value / 1024.0
        # ensure we reserve/allocate enough space by rounding up to nearest GB
        gb_int = int(math.ceil(gb_float))
    return gb_int


if hasattr(inspect, 'getfullargspec'):
    getargspec = inspect.getfullargspec
else:
    getargspec = inspect.getargspec


def expects_func_args(*args):
    def _decorator_checker(dec):
        @functools.wraps(dec)
        def _decorator(f):
            base_f = get_wrapped_function(f)
            argspec = getargspec(base_f)
            if argspec[1] or argspec[2] or set(args) <= set(argspec[0]):
                # NOTE (ndipanov): We can't really tell if correct stuff will
                # be passed if it's a function with *args or **kwargs so
                # we still carry on and hope for the best
                return dec(f)
            else:
                raise TypeError(_("Decorated function %(f_name)s does not "
                                  "have the arguments expected by the "
                                  "decorator %(d_name)s") %
                                {'f_name': base_f.__name__,
                                 'd_name': dec.__name__})
        return _decorator
    return _decorator_checker


def is_port_active(neutron_port):
    """Checks if port is active.

    :param neutron_port: dict containing port information as returned by
                         neutron client's 'show_port'
    """
    return (neutron_port['status'] == n_const.PORT_STATUS_ACTIVE)


def reraise(tp, value, tb=None):
    try:
        if value is None:
            value = tp()
        if value.__traceback__ is not tb:
            raise value.with_traceback(tb)
        raise value
    finally:
        value = None
        tb = None
