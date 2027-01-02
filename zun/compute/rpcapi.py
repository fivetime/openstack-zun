#    Copyright 2016 IBM Corp.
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

import functools

import oslo_messaging as messaging

from zun.api import servicegroup
from zun.common import exception
from zun.common import profiler
from zun.common.i18n import _
from zun.common import rpc_service
from zun.compute import in_parts
import zun.conf
from zun import objects

# Seconds an exec's reply may take beyond the command's own timeout. It has
# to outlast the node's own wait past that timeout -- the CRI driver gives
# the runtime 15 seconds (cri/driver.py EXEC_REPLY_MARGIN) to kill the
# command and drain its output -- or the caller is told the node stopped
# answering instead of why the command was stopped.
EXEC_REPLY_MARGIN = 30


def check_container_host(func):
    """Verify that the container names a compute host, and that it is up.

    Everything wearing this decorator acts on one existing container, so it has
    to reach the node holding it. A container with no host reaches none: the
    message goes to the shared topic and whichever node picks it up runs it,
    against a container it does not have. That fails in whatever way the
    operation fails when its target is missing, which is rarely an error the
    caller can read -- an empty answer, or a command that ran nowhere.

    A capsule's containers are the case that finds this: only the capsule
    records its host.
    """
    @functools.wraps(func)
    def wrap(self, context, container, *args, **kwargs):
        if container.host is None:
            raise exception.Invalid(
                _('Container %s is not on any host, so there is nowhere to '
                  'send this request') % container.uuid)
        services = objects.ZunService.list_by_binary(context, 'zun-compute')
        api_servicegroup = servicegroup.ServiceGroup()
        up_hosts = [service.host for service in services
                    if api_servicegroup.service_is_up(service)]
        if container.host not in up_hosts:
            raise exception.ContainerHostNotUp(container=container.uuid,
                                               host=container.host)
        return func(self, context, container, *args, **kwargs)
    return wrap


@profiler.trace_cls("rpc")
class API(rpc_service.API):
    """Client side of the container compute rpc API.

    API version history:

        * 1.0 - Initial version.
        * 1.1 - Add image endpoints.
        * 1.2 - Add container_sample and container_sizes: readings and
                writable-layer sizes taken when asked, for many containers
                of one host in one call.
        * 1.3 - Add host_sample: a reading of every object of the asked
                types on one host.
        * 1.4 - Add container_exec_stream, which makes an exec for
                zun-wsproxy to start and stream, and container_exec_kill,
                which the proxy casts when it gives up on one.
        * 1.5 - Add container_logs_apart: the logs with what was written
                to each stream told apart.
        * 1.6 - Add container_logs_more: the rest of a log too long for
                one message of the broker.
    """

    def __init__(self, context=None, topic=None):
        if topic is None:
            zun.conf.CONF.import_opt(
                'topic', 'zun.conf.compute', group='compute')

        super(API, self).__init__(
            context, topic=zun.conf.CONF.compute.topic)

    def container_create(self, context, host, container, limits,
                         requested_networks, requested_volumes, run,
                         pci_requests):
        self._cast(host, 'container_create', limits=limits,
                   requested_networks=requested_networks,
                   requested_volumes=requested_volumes,
                   container=container,
                   run=run,
                   pci_requests=pci_requests)

    @check_container_host
    def container_delete(self, context, container, force=False,
                         grace_period=None):
        # Sent only when there is one: a host that does not take it yet
        # is told what it always was.
        timed = {} if grace_period is None else {'grace_period': grace_period}
        return self._cast(container.host, 'container_delete',
                          container=container, force=force, **timed)

    @check_container_host
    def container_show(self, context, container):
        # With a time of its own: a host that died is asked until its
        # service is counted as down, and each look at one of its
        # containers would wait the whole rpc_response_timeout and fail,
        # where a list, which reads the records, answers at once.
        try:
            return self._call_bounded(
                container.host, 'container_show',
                zun.conf.CONF.compute.show_rpc_timeout,
                container=container)
        except messaging.MessagingTimeout:
            raise exception.ContainerHostDidNotAnswer(
                container=container.uuid, host=container.host)

    def container_rebuild(self, context, container, run):
        self._cast(container.host, 'container_rebuild', container=container,
                   run=run)

    def container_reboot(self, context, container, timeout):
        self._cast(container.host, 'container_reboot', container=container,
                   timeout=timeout)

    def container_stop(self, context, container, timeout, signal=None):
        # The signal (1.54) is sent only when one was asked for, so that a
        # compute node older than it still takes the call.
        extra = {'signal': signal} if signal else {}
        self._cast(container.host, 'container_stop', container=container,
                   timeout=timeout, **extra)

    def container_start(self, context, container):
        self._cast(container.host, 'container_start', container=container)

    def container_pause(self, context, container):
        self._cast(container.host, 'container_pause', container=container)

    def container_unpause(self, context, container):
        self._cast(container.host, 'container_unpause', container=container)

    @check_container_host
    def container_logs(self, context, container, stdout, stderr,
                       timestamps, tail, since):
        return self._whole(container, self._call(
            container.host, 'container_logs', container=container,
            stdout=stdout, stderr=stderr, timestamps=timestamps, tail=tail,
            since=since))

    def _whole(self, container, answer):
        """A log, however many messages it takes."""
        return in_parts.taken(
            answer, lambda token, number: self._call(
                container.host, 'container_logs_more', container=container,
                token=token, number=number))

    @check_container_host
    def container_logs_apart(self, context, container, timestamps, tail,
                             since):
        return self._whole(container, self._call(
            container.host, 'container_logs_apart', container=container,
            timestamps=timestamps, tail=tail, since=since))

    @check_container_host
    def container_logs_url(self, context, container, stdout, stderr):
        return self._call(container.host, 'container_logs_url',
                          container=container, stdout=stdout, stderr=stderr)

    @check_container_host
    def container_exec(self, context, container, command, run, interactive,
                       detach=False, timeout=None):
        extra = {'detach': True} if detach else {}
        if timeout:
            # The reply comes when the command is done, so the RPC waits
            # the command's own timeout and a little more -- not the global
            # rpc_response_timeout, which a long command would outlive and
            # a short one should not have to wait out.
            return self._call_bounded(
                container.host, 'container_exec',
                timeout + EXEC_REPLY_MARGIN,
                container=container, command=command, run=run,
                interactive=interactive, timeout=timeout)
        return self._call(container.host, 'container_exec',
                          container=container, command=command, run=run,
                          interactive=interactive, **extra)

    @check_container_host
    def container_exec_stream(self, context, container, command, stdin,
                              **session):
        # Short: the command is made, not started -- the proxy starts it.
        # What a session adds (1.68) is sent only when asked for: a node
        # not yet on the code that takes it is asked what it always was.
        return self._call(container.host, 'container_exec_stream',
                          container=container, command=command, stdin=stdin,
                          **session)

    def container_exec_kill(self, context, host, exec_id):
        # From zun-wsproxy, which holds no container object, only what the
        # exec's token says: the node and the runtime's id for the exec.
        self._cast(host, 'container_exec_kill', exec_id=exec_id)

    @check_container_host
    def container_exec_resize(self, context, container, exec_id, height,
                              width):
        return self._call(container.host, 'container_exec_resize',
                          exec_id=exec_id, height=height, width=width)

    def container_kill(self, context, container, signal):
        self._cast(container.host, 'container_kill', container=container,
                   signal=signal)

    @check_container_host
    def container_update(self, context, container, patch):
        return self._call(container.host, 'container_update',
                          container=container, patch=patch)

    def resize_container(self, context, container, patch):
        self._cast(container.host, 'resize_container',
                   container=container, patch=patch)

    @check_container_host
    def container_attach(self, context, container):
        return self._call(container.host, 'container_attach',
                          container=container)

    @check_container_host
    def container_attach_stream(self, context, container, logs=False):
        return self._call(container.host, 'container_attach_stream',
                          container=container, logs=logs)

    @check_container_host
    def container_resize(self, context, container, height, width):
        return self._call(container.host, 'container_resize',
                          container=container, height=height, width=width)

    @check_container_host
    def container_top(self, context, container, ps_args):
        return self._call(container.host, 'container_top',
                          container=container, ps_args=ps_args)

    @check_container_host
    def container_get_archive(self, context, container, path, encode_data,
                              stat_only=False):
        extra = {'stat_only': True} if stat_only else {}
        return self._call(container.host, 'container_get_archive',
                          container=container, path=path,
                          encode_data=encode_data, **extra)

    @check_container_host
    def container_put_archive(self, context, container, path, data,
                              decode_data, options=None):
        extra = {'options': options} if options else {}
        return self._call(container.host, 'container_put_archive',
                          container=container, path=path, data=data,
                          decode_data=decode_data, **extra)

    @check_container_host
    def container_stats(self, context, container):
        return self._call(container.host, 'container_stats',
                          container=container)

    def _call_bounded(self, server, method, rpc_timeout, **kwargs):
        # One node at a time is asked with its own deadline, so a node that
        # does not answer costs the caller that deadline and not the
        # global rpc_response_timeout. Not named timeout: that is also an
        # argument of the calls themselves (container_exec, 1.57).
        cctxt = self._client.prepare(server=server, timeout=rpc_timeout)
        return cctxt.call(self._context, method, **kwargs)

    def container_sample(self, context, host, containers, interval=0):
        return self._call_bounded(
            host, 'container_sample',
            zun.conf.CONF.compute.stats_rpc_timeout + int(interval or 0),
            containers=containers, interval=interval)

    def host_sample(self, context, host, types=None, label=None,
                    interval=0):
        return self._call_bounded(
            host, 'host_sample',
            zun.conf.CONF.compute.stats_rpc_timeout + int(interval or 0),
            types=types, label=label, interval=interval)

    def container_sizes(self, context, host, containers):
        return self._call_bounded(
            host, 'container_sizes',
            zun.conf.CONF.compute.stats_rpc_timeout,
            containers=containers)

    @check_container_host
    def capsule_stats(self, context, capsule):
        return self._call_bounded(
            capsule.host, 'capsule_stats',
            zun.conf.CONF.compute.stats_rpc_timeout, capsule=capsule)

    @check_container_host
    def capsule_extend_volume(self, context, capsule, volume_id, requested_gib):
        return self._call(capsule.host, 'capsule_extend_volume',
                          capsule=capsule, volume_id=volume_id,
                          requested_gib=requested_gib)

    def capsule_update_file(self, context, capsule, container_path, contents):
        return self._call(capsule.host, 'capsule_update_file', capsule=capsule,
                          container_path=container_path, contents=contents)

    @check_container_host
    def container_commit(self, context, container, repository, tag,
                         options=None):
        extra = {'options': options} if options else {}
        return self._call(container.host, 'container_commit',
                          container=container, repository=repository, tag=tag,
                          **extra)

    def add_security_group(self, context, container, security_group):
        return self._cast(container.host, 'add_security_group',
                          container=container, security_group=security_group)

    def remove_security_group(self, context, container, security_group):
        return self._cast(container.host, 'remove_security_group',
                          container=container, security_group=security_group)

    def image_delete(self, context, image, host):
        self._cast(host, 'image_delete', image=image)

    def image_pull(self, context, image, host):
        self._cast(host, 'image_pull', image=image)

    def scheduling_changed(self, context, host):
        self._cast(host, 'scheduling_changed')

    def image_search(self, context, image, image_driver, exact_match,
                     registry, host=None):
        return self._call(host, 'image_search', image=image,
                          image_driver_name=image_driver,
                          exact_match=exact_match,
                          registry=registry)

    def capsule_create(self, context, host, capsule,
                       requested_networks, requested_volumes, limits):
        self._cast(host, 'capsule_create',
                   capsule=capsule,
                   requested_networks=requested_networks,
                   requested_volumes=requested_volumes,
                   limits=limits)

    def capsule_move(self, context, capsule, move_uuid):
        """Tell the host a capsule was moved to that it is to make it."""
        self._cast(capsule.host, 'capsule_move', capsule=capsule,
                   move_uuid=move_uuid)

    def capsule_move_abandon(self, context, capsule, move_uuid):
        """Tell the host a capsule was moved to that the move is given up."""
        self._cast(capsule.host, 'capsule_move_abandon', capsule=capsule,
                   move_uuid=move_uuid)

    def container_move(self, context, container, move_uuid):
        """Tell the host a container was moved to that it is to make it."""
        self._cast(container.host, 'container_move', container=container,
                   move_uuid=move_uuid)

    def container_move_abandon(self, context, container, move_uuid):
        """Tell the host a container was moved to that the move is given up."""
        self._cast(container.host, 'container_move_abandon',
                   container=container, move_uuid=move_uuid)

    def capsule_delete(self, context, capsule):
        return self._call(capsule.host, 'capsule_delete',
                          capsule=capsule)

    def network_detach(self, context, container, network):
        self._cast(container.host, 'network_detach',
                   container=container, network=network)

    def network_attach(self, context, container, requested_network):
        self._cast(container.host, 'network_attach',
                   container=container,
                   requested_network=requested_network)

    def network_create(self, context, neutron_net_id):
        host = None
        return self._call(host, 'network_create',
                          neutron_net_id=neutron_net_id)

    def network_delete(self, context, network):
        host = None
        return self._call(host, 'network_delete',
                          network=network)
