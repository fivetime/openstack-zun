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

"""Handles all requests relating to compute resources (e.g. containers,
networking and storage of containers, and compute hosts on which they run)."""

import concurrent.futures

from oslo_db import exception as db_exc
from oslo_log import log as logging

from zun.common import consts
from zun.common import exception
from zun.common.i18n import _
from zun.common import profiler
from zun.compute import container_actions
from zun.compute import rpcapi
import zun.conf
from zun.container import exec_output
from zun import objects
from zun.scheduler.client import query as scheduler_client
from zun.volume import cinder_api
from zun.websocket import channel
from zun.websocket import console_token
from zun.websocket import exec_token


CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)


#: How many compute nodes one request asks at the same time.
_FANOUT_WORKERS = 16


def _by_host(objects_):
    hosts = {}
    for obj in objects_:
        if obj.host:
            hosts.setdefault(obj.host, []).append(obj)
    return hosts


@profiler.trace_cls("rpc")
class API(object):
    """API for interacting with the compute manager."""

    def __init__(self, context):
        self.rpcapi = rpcapi.API(context=context)
        self.scheduler_client = scheduler_client.SchedulerClient()
        super(API, self).__init__()

    def _record_action_start(self, context, container, action):
        objects.ContainerAction.action_start(context, container.uuid,
                                             action, want_result=False)

    def container_create(self, context, new_container, extra_spec,
                         requested_networks, requested_volumes, run,
                         pci_requests=None):
        requested_host = extra_spec.get('requested_host')
        if requested_host:
            self._validate_host(context, new_container, requested_host,
                                requested_volumes)

        try:
            host_state = self._schedule_container(context, new_container,
                                                  extra_spec)
        except exception.NoValidHost:
            new_container.status = consts.ERROR
            new_container.status_reason = _(
                "There are not enough hosts available.")
            new_container.save(context)
            # No node has the container, so its delete only drops the
            # record (the API deletes on a node only a container with a
            # host): what it made from sizes goes now or never.
            self.delete_unused_volumes(context, requested_volumes)
            return
        except Exception:
            new_container.status = consts.ERROR
            new_container.status_reason = _("Unexpected exception occurred.")
            new_container.save(context)
            raise

        # NOTE(mkrai): Intent here is to check the existence of image
        # before proceeding to create container. If image is not found,
        # container create will fail with 400 status.
        if CONF.api.enable_image_validation:
            try:
                images = self.rpcapi.image_search(
                    context, new_container.image,
                    new_container.image_driver, True, new_container.registry,
                    host_state['host'])
                if not images:
                    raise exception.ImageNotFound(image=new_container.image)
                if len(images) > 1:
                    raise exception.Conflict('Multiple images exist with same '
                                             'name. Please use the container '
                                             'uuid instead.')
            except exception.OperationNotSupported:
                LOG.info("Skip validation since search is not supported for "
                         "image '%(image)s' and image driver '%(driver)s'.",
                         {'image': new_container.image,
                          'driver': new_container.image_driver})
            except exception.ReferenceInvalidFormat:
                raise exception.InvalidValue(_("The format of image name '%s' "
                                               "is invalid.")
                                             % new_container.image)
            except Exception as e:
                LOG.warning("Skip validation since image search failed with "
                            "unexpected exception: %s", str(e))

        try:
            self._record_action_start(context, new_container,
                                      container_actions.CREATE)
        except db_exc.DBReferenceError:
            # Its record went while this request was choosing a node for
            # it: deleted, by a request that found it on no node and
            # dropped it. Nothing has been sent to a node. An answer,
            # where the database's refusal was this service failing.
            self.delete_unused_volumes(context, requested_volumes)
            raise exception.Conflict(_(
                "Container %s was deleted while it was being created")
                % new_container.uuid)
        self.rpcapi.container_create(context, host_state['host'],
                                     new_container, host_state['limits'],
                                     requested_networks, requested_volumes,
                                     run, pci_requests)

    @staticmethod
    def delete_unused_volumes(context, requested_volumes):
        """Delete the volumes made from sizes for a create that is over.

        Only for a create no node was asked to do: a node that was deletes
        them with the container, or when its own attach fails.
        """
        made = [volmap.cinder_volume_id
                for volmaps in (requested_volumes or {}).values()
                for volmap in volmaps
                if volmap.auto_remove and volmap.cinder_volume_id]
        if made:
            cinder_api.CinderAPI(context).delete_unused_volumes(made)

    def _validate_host(self, context, container, host, requested_volumes):
        """Check whether compute nodes exist by validating the host.
        If host is supplied, we can lookup the ComputeNode in
        the API DB.

        :param context: The API request context.
        :param host: Target host.
        :param requested_volumes: the requested volumes.
        :raises: exception.RequestedHostNotFound if we find no compute nodes
                 with host and/or hypervisor_hostname.
        """

        if host:
            # When host is specified.
            try:
                objects.ComputeNode.get_by_name(context, host)
            except exception.ComputeNodeNotFound:
                LOG.info('No compute node record found for host %(host)s.',
                         {'host': host})
                container.destroy(context)
                for volmap in requested_volumes[container.uuid]:
                    try:
                        volmap._destroy_volume(context)
                    except exception.VolumeNotFound:
                        pass
                raise exception.RequestedHostNotFound(host=host)

    def _schedule_container(self, context, new_container, extra_spec):
        dests = self.scheduler_client.select_destinations(context,
                                                          [new_container],
                                                          extra_spec)
        return dests[0]

    def container_delete(self, context, container, *args, **kwargs):
        self._record_action_start(context, container, container_actions.DELETE)
        return self.rpcapi.container_delete(context, container, *args,
                                            **kwargs)

    def container_show(self, context, container):
        return self.rpcapi.container_show(context, container)

    def container_rebuild(self, context, container, run):
        self._record_action_start(context, container,
                                  container_actions.REBUILD)
        return self.rpcapi.container_rebuild(context, container, run)

    def container_reboot(self, context, container, *args):
        self._record_action_start(context, container, container_actions.REBOOT)
        return self.rpcapi.container_reboot(context, container, *args)

    def container_stop(self, context, container, *args, **kwargs):
        self._record_action_start(context, container, container_actions.STOP)
        return self.rpcapi.container_stop(context, container, *args,
                                          **kwargs)

    def container_start(self, context, container):
        self._record_action_start(context, container, container_actions.START)
        return self.rpcapi.container_start(context, container)

    def container_pause(self, context, container):
        self._record_action_start(context, container, container_actions.PAUSE)
        return self.rpcapi.container_pause(context, container)

    def container_unpause(self, context, container):
        self._record_action_start(context, container,
                                  container_actions.UNPAUSE)
        return self.rpcapi.container_unpause(context, container)

    def container_logs(self, context, container, stdout, stderr,
                       timestamps, tail, since):
        return self.rpcapi.container_logs(context, container, stdout, stderr,
                                          timestamps, tail, since)

    def container_logs_apart(self, context, container, timestamps, tail,
                             since):
        return self.rpcapi.container_logs_apart(context, container,
                                                timestamps, tail, since)

    def container_logs_url(self, context, container, stdout, stderr):
        answer = self.rpcapi.container_logs_url(context, container,
                                                stdout, stderr)
        base = answer.get('proxy_base') or CONF.websocket_proxy.base_url
        # Same shape attach answers with, plus what tells the proxy which of
        # a container's two sessions this is.
        token = console_token.wrap(console_token.LOGS, container.uuid,
                                   answer.get('token'))
        return '%s?token=%s&uuid=%s&stream=logs' % (
            base, token, container.uuid)

    def container_exec(self, context, container, *args, **kwargs):
        data = self.rpcapi.container_exec(context, container, *args,
                                          **kwargs)
        if 'output_b64' in data:
            # A command run and waited for, answered by a node that sends
            # its output as base64 (ExecOutput.as_wire). A node that
            # predates it answers `output` alone, which is passed on.
            wire = {k: data.pop(k) for k in list(data) if k.endswith('_b64')}
            wire['output_truncated'] = data.pop('output_truncated', [])
            data.update(exec_output.client_fields(wire))
        token = data.pop('token', None)
        exec_id = data.get('exec_id')
        # The node running the container says which proxy reaches it; only it
        # knows. Falling back to this service's own setting keeps a
        # single-host deployment working, and is wrong on any other.
        base = data.pop('proxy_base', None) or CONF.websocket_proxy.base_url
        if token:
            token = console_token.wrap(console_token.EXEC, container.uuid,
                                       token, exec_id=exec_id)
            data['proxy_url'] = '%s?token=%s&uuid=%s&exec_id=%s' % (
                base, token, container.uuid, exec_id)
        else:
            data['proxy_url'] = None
        return data

    def container_exec_stream(self, context, container, command, stdin,
                              timeout, **session):
        """Make an exec and answer where it is streamed from (1.59).

        The node makes the command and does not start it; zun-wsproxy does,
        once a client connects with the token answered here. What the proxy
        needs is sealed into that token rather than stored, see exec_token.
        """
        # Refused before anything is made on the node.
        exec_token.ensure_enabled()
        data = self.rpcapi.container_exec_stream(context, container,
                                                 command, stdin, **session)
        token = exec_token.seal({
            'uuid': container.uuid,
            'host': container.host,
            'target': data['target'],
            'stdin': bool(stdin),
            'timeout': timeout,
        })
        token = console_token.wrap(console_token.STREAM, container.uuid, token,
                                   ttl=CONF.websocket_proxy.exec_token_ttl)
        base = data.get('proxy_base') or CONF.websocket_proxy.base_url
        return {
            'output': None,
            'exit_code': None,
            'exec_id': data['exec_id'],
            'proxy_url': '%s?stream=exec&uuid=%s&token=%s' % (
                base, container.uuid, token),
            # The framing the proxy speaks to its client. Whether stdin can
            # be closed (255) is the runtime's to say, and the proxy says it
            # in the X-Zun-Exec-Protocol header of its 101 answer.
            'protocol': channel.V5,
        }

    def container_exec_resize(self, context, container, *args):
        return self.rpcapi.container_exec_resize(context, container, *args)

    def container_kill(self, context, container, *args):
        self._record_action_start(context, container, container_actions.KILL)
        return self.rpcapi.container_kill(context, container, *args)

    def container_update(self, context, container, *args):
        return self.rpcapi.container_update(context, container, *args)

    def container_attach_stream(self, context, container, logs=False):
        """Where a container is attached to over the proxy's stream (1.67).

        The same proxy and the same sealed token as a streamed exec, and
        the same framing: a channel byte before each message, and one that
        ends the input while the output goes on -- which the daemon's
        websocket, the other attach, has no way to say.
        """
        exec_token.ensure_enabled()
        data = self.rpcapi.container_attach_stream(context, container,
                                                   logs=logs)
        if container.status != consts.RUNNING:
            # For the proxy, which otherwise refuses one not running
            # (1.70). Said here and not by the node, whose answer is the
            # same either way.
            data['target']['before_start'] = True
        token = exec_token.seal({
            'uuid': container.uuid,
            'host': container.host,
            'target': data['target'],
            # One made without input has nothing to write into (1.78).
            'stdin': bool(container.interactive),
            'timeout': None,
        })
        token = console_token.wrap(console_token.STREAM, container.uuid, token,
                                   ttl=CONF.websocket_proxy.exec_token_ttl)
        base = data.get('proxy_base') or CONF.websocket_proxy.base_url
        return {
            'proxy_url': '%s?stream=exec&uuid=%s&token=%s' % (
                base, container.uuid, token),
            'protocol': channel.V5,
        }

    def container_attach(self, context, container):
        answer = self.rpcapi.container_attach(context, container)
        # Older computes answer with the token alone; newer ones name the
        # proxy that can actually reach the session.
        if isinstance(answer, dict):
            token = answer.get('token')
            base = answer.get('proxy_base') or CONF.websocket_proxy.base_url
        else:
            token, base = answer, CONF.websocket_proxy.base_url
        token = console_token.wrap(console_token.ATTACH, container.uuid, token)
        return '%s?token=%s&uuid=%s' % (base, token, container.uuid)

    def container_resize(self, context, container, *args):
        return self.rpcapi.container_resize(context, container, *args)

    def container_top(self, context, container, *args):
        return self.rpcapi.container_top(context, container, *args)

    def container_get_archive(self, context, container, *args, **kwargs):
        return self.rpcapi.container_get_archive(context, container, *args,
                                                 **kwargs)

    def add_security_group(self, context, container, *args):
        self._record_action_start(context, container,
                                  container_actions.ADD_SECURITY_GROUP)
        return self.rpcapi.add_security_group(context, container, *args)

    def remove_security_group(self, context, container, *args):
        self._record_action_start(context, container,
                                  container_actions.REMOVE_SECURITY_GROUP)
        return self.rpcapi.remove_security_group(context, container, *args)

    def container_put_archive(self, context, container, *args, **kwargs):
        return self.rpcapi.container_put_archive(context, container, *args,
                                                 **kwargs)

    def _fan_out(self, method, by_host, **kwargs):
        """Ask every host its share at once; one slow host costs only itself.

        Answers (merged results by uuid, {host: reason} for each host that
        failed). A host that failed is named rather than left out: a caller
        reading "no figure" has to be able to tell "nothing there" from
        "could not ask".
        """
        results, failed = {}, {}
        if not by_host:
            return results, failed
        workers = min(len(by_host), _FANOUT_WORKERS)
        with concurrent.futures.ThreadPoolExecutor(workers) as pool:
            asks = {pool.submit(method, host, members, **kwargs): host
                    for host, members in by_host.items()}
            for done in concurrent.futures.as_completed(asks):
                host = asks[done]
                try:
                    results.update(done.result() or {})
                except Exception as exc:                # noqa: BLE001
                    LOG.warning('could not read containers on %(host)s: '
                                '%(err)s', {'host': host, 'err': exc})
                    failed[host] = type(exc).__name__
        return results, failed

    def container_sample(self, context, containers, interval=0):
        """Readings of these containers, taken now; see manager."""
        return self._fan_out(
            lambda host, members, **kw: self.rpcapi.container_sample(
                context, host, members, **kw),
            _by_host(containers), interval=interval)

    def host_sample(self, context, host, types=None, label=None,
                    interval=0):
        """Every object of these types on one host, read now."""
        return self.rpcapi.host_sample(context, host, types=types,
                                       label=label, interval=interval)

    def container_sizes(self, context, containers):
        """Writable-layer sizes of these containers, measured now."""
        return self._fan_out(
            lambda host, members: self.rpcapi.container_sizes(
                context, host, members),
            _by_host(containers))

    def container_stats(self, context, container):
        return self.rpcapi.container_stats(context, container)

    def capsule_stats(self, context, capsule):
        return self.rpcapi.capsule_stats(context, capsule)

    def capsule_extend_volume(self, context, capsule, volume_id, requested_gib):
        return self.rpcapi.capsule_extend_volume(context, capsule, volume_id,
                                                 requested_gib)

    def capsule_update_file(self, context, capsule, container_path, contents):
        return self.rpcapi.capsule_update_file(context, capsule,
                                               container_path, contents)

    def container_commit(self, context, container, *args, **kwargs):
        self._record_action_start(context, container, container_actions.COMMIT)
        return self.rpcapi.container_commit(context, container, *args,
                                            **kwargs)

    def image_delete(self, context, image):
        return self.rpcapi.image_delete(context, image, image.host)

    def image_pull(self, context, image):
        return self.rpcapi.image_pull(context, image, image.host)

    def image_search(self, context, image, image_driver, exact_match, *args):
        return self.rpcapi.image_search(context, image, image_driver,
                                        exact_match, *args)

    def network_detach(self, context, container, *args):
        self._record_action_start(context, container,
                                  container_actions.NETWORK_DETACH)
        return self.rpcapi.network_detach(context, container, *args)

    def network_attach(self, context, container, *args):
        self._record_action_start(context, container,
                                  container_actions.NETWORK_ATTACH)
        return self.rpcapi.network_attach(context, container, *args)

    def network_create(self, context, *args):
        return self.rpcapi.network_create(context, *args)

    def network_delete(self, context, *args):
        return self.rpcapi.network_delete(context, *args)

    def resize_container(self, context, container, *args):
        return self.rpcapi.resize_container(context, container, *args)
