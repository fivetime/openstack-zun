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

import contextlib
import datetime
import functools
import io
import math
import os
import threading
import time
import types

import grpc
from grpc import _channel as grpc_channel
from grpc import _common as grpc_common
from grpc import _utilities as grpc_utilities
from grpc._cython import cygrpc
import base64
import collections
import json
import posixpath
import shlex
import signal
import stat as stat_lib
import sys
import tarfile
from oslo_concurrency import lockutils
from oslo_log import log as logging
from oslo_utils import excutils
from oslo_utils import fileutils
from oslo_utils import timeutils
from oslo_utils import units
from oslo_utils import uuidutils

from zun.common import consts
from zun.common import context as zun_context
from zun.common import exception
from zun.common import refusals
from zun.common.i18n import _
from zun.common import utils
from zun.compute import reasons
import zun.conf
from zun.container import driver
from zun.container import ended
from zun.container import exec_output
from zun.container import pieces
from zun.container import orphan
from zun.container.cri import commit as cri_commit
from zun.container.cri import healthcheck
from zun.container.cri import hostio
from zun.container.cri import hostsfile
from zun.container.cri import logfiles
from zun.container.cri import placeholders
from zun.container.cri import imagegroups
from zun.container.cri import nri
from zun.container.cri import resources as cri_resources
from zun.criapi import api_pb2
from zun.criapi import api_pb2_grpc
from zun.criapi import ctrd_content_pb2_grpc
from zun.criapi import ctrd_diff_pb2_grpc
from zun.criapi import ctrd_images_pb2
from zun.criapi import ctrd_images_pb2_grpc
from zun.criapi import snapshots_pb2
from zun.criapi import snapshots_pb2_grpc
from zun.criapi import tasks_pb2
from zun.criapi import tasks_pb2_grpc
from zun.image import cache as image_cache
from zun.image import driver as img_driver
from zun.image import guard as image_guard
from zun import monkey_patch
from zun.network import neutron
from zun.network import os_vif_util
from zun import objects
from zun.scheduler.filters import share_volume_filter
from zun.volume import at_start
from zun.volume import guest_volume
from zun.volume import storage_link
from zun.volume import storage_network
from zun.volume import storage_tls
from zun.websocket import gate_permit
from zun.websocket import log_follow
from zun.websocket import sizes


CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

# Seconds past a command's own timeout before the exec call is abandoned.
# Covers the runtime killing the command at its timeout and then waiting its
# configured drain period for held output. Must keep cri_exec_timeout plus
# this below [DEFAULT] rpc_response_timeout, or the API answers 504 first.
EXEC_REPLY_MARGIN = 15

# The longest wait between looks at a running init container, in seconds.
INIT_CONTAINER_POLL_MAX = 5

# How long a failed init or sidecar container waits before it runs again,
# kubelet's figures: 10 seconds, doubling, 5 minutes at most.
INIT_BACKOFF_FIRST = 10
INIT_BACKOFF_MAX = 300


def _init_backoff(failures):
    """Seconds to wait after this many failures, counted from 1."""
    return min(INIT_BACKOFF_FIRST * 2 ** max(failures - 1, 0),
               INIT_BACKOFF_MAX)


_is_sidecar = ended.is_sidecar


_sidecars_of = ended.sidecars_of


def _grpc_on_native_threads():
    """Give gRPC back the real threading primitives.

    eventlet's monkey patch swaps the threading module's locks and
    conditions for green ones, and gRPC guards its channel state with those.
    A green lock only works between greenlets on one hub; contended from
    two native threads it tries to switch a greenlet that lives on another
    thread's hub -- "greenlet.error: Cannot switch to a different thread" --
    and every tpool worker ends up parked in a private hub waiting for a
    wake-up that will never cross threads. Measured: with six capsules'
    probes and stats going through tpool, all twenty workers were stuck
    inside a minute and the service answered nothing.

    gRPC never yields to the hub anyway (its waits are in C), so the green
    primitives bought it nothing. This rebinds the module globals the grpc
    package reads at call time; the same rebinding is what the stress test
    behind this comment proved: forty concurrent callers, seven hundred
    calls, two seconds, against a deadlock at zero.

    On native threads (OS_ZUN_DISABLE_EVENTLET_PATCHING) nothing was
    patched and gRPC already holds the real ones: nothing to do.

    Returns the modules rebound, for the test that pins this down.
    """
    if monkey_patch.concurrency_mode_threading():
        return []
    from eventlet import patcher
    native = patcher.original('threading')
    rebound = []
    for mod in (grpc_channel, grpc_utilities, grpc_common, cygrpc):
        if getattr(mod, 'threading', None) is not None:
            mod.threading = native
            rebound.append(mod)
    return rebound


_GRPC_NATIVE = _grpc_on_native_threads()


# Calls that only read. Everything else changes something and gets the
# longer request bound; a call missing from both lists is still bounded.
_READ_CALLS = frozenset([
    # CRI runtime service
    'Version', 'Status', 'RuntimeConfig',
    'ListPodSandbox', 'PodSandboxStatus',
    'ListContainers', 'ContainerStatus',
    'ContainerStats', 'ListContainerStats',
    'PodSandboxStats', 'ListPodSandboxStats',
    'ListMetricDescriptors', 'ListPodSandboxMetrics',
    # CRI image service
    'ListImages', 'ImageStatus', 'ImageFsInfo',
    # containerd's own task and snapshot services
    'Get', 'List', 'Mounts', 'Stat', 'Usage',
])

# Calls whose request carries a timeout the runtime itself honours: the
# grace a stop allows before it kills, the time a command is let run. The
# call has to outlast that, or it is abandoned before the runtime has done
# what it was asked.
_CALLS_WITH_THEIR_OWN_TIMEOUT = frozenset(['StopContainer', 'ExecSync'])
# ⚠️ A stop that does not end in time gets its VM killed (_delete_sandbox),
# and a VM runtime stopping a sandbox may first be writing back what the
# guest has not: killed, the guest loses it. These have a bound of their own.
_STOP_CALLS = frozenset(['StopPodSandbox', 'StopContainer'])

# containerd keeps at most this much of each stream of a synchronous exec
# and drops the rest without saying so (maxStreamSize in
# internal/cri/server/container_execsync.go). With its default
# max_send_message_size, also 16 MiB, an answer that large is refused
# before it is sent; a runtime configured to send more can reach it.
RUNTIME_EXEC_STREAM_MAX = 16 * 1024 * 1024
# gRPC's own default refuses any answer over 4 MiB, so a command printing
# more than that failed with RESOURCE_EXHAUSTED instead of returning its
# output. Large enough for both streams at the runtime's limit; the
# connection is to the runtime on this node.
MAX_RECEIVE_MESSAGE_LENGTH = 2 * RUNTIME_EXEC_STREAM_MAX + 1024 * 1024


def _deadline_for(method, request):
    """Seconds a call to the runtime may take before it is abandoned."""
    if method == 'PullImage':
        return CONF.cri_pull_timeout
    if method in _READ_CALLS:
        return CONF.cri_read_timeout
    deadline = CONF.cri_request_timeout
    if method in _STOP_CALLS and CONF.cri_stop_timeout:
        deadline = CONF.cri_stop_timeout
    if method in _CALLS_WITH_THEIR_OWN_TIMEOUT:
        deadline += int(getattr(request, 'timeout', 0) or 0)
    return deadline


class _Bounded(object):
    """A gRPC stub whose every call has a deadline.

    gRPC gives a call no deadline unless it is asked to, and a call with
    none can wait forever. That is not hypothetical: when a sandbox's shim
    stops answering, containerd does not answer about it either, and a
    statistics call that covers the whole node -- ListContainerStats --
    does not answer at all. Measured on the testbed after a guest kernel
    left one shim stuck: nineteen of the twenty worker threads were each
    waiting in a ListContainerStats that would never return, the twentieth
    in the StopPodSandbox of a delete, and every exec, log and status call
    for the node's other, healthy capsules queued behind them and timed
    out as a 504 -- while the node kept its heartbeat and looked up.
    Asked directly, containerd answered for those healthy capsules in a
    second.

    A deadline the caller passes is kept; one it does not pass is chosen
    by what the call does (_deadline_for).
    """

    def __init__(self, stub):
        self._stub = stub

    def __getattr__(self, name):
        call = getattr(self._stub, name)
        if not callable(call):
            return call

        def bounded(request, *args, **kwargs):
            if kwargs.get('timeout') is None:
                kwargs['timeout'] = _deadline_for(name, request)
            if name == 'PullImage':
                # The one call that is stopped when the disk fills up.
                pull = call.future(request, *args, **kwargs)
                with image_guard.stopped_by(pull.cancel):
                    return pull.result()
            return call(request, *args, **kwargs)
        return bounded


def _off_hub(stub):
    """A gRPC stub whose every call runs on a native thread, with a deadline.

    See CriDriver.__init__ for why the thread, _grpc_on_native_threads for
    what makes it safe, and _Bounded for why the deadline: a thread that is
    never given back is a smaller pool, and the pool is small. Only for
    stubs whose calls are all unary: a streaming call would come back as an
    iterator that blocks the hub on each step.

    On native threads there is no hub to keep free: the caller's thread is
    already a native one, and the deadline is all that is left to add.
    tpool must not be used there at all -- without the monkey patch a
    Proxy called from any native thread but the first never returns.
    """
    if monkey_patch.concurrency_mode_threading():
        return _Bounded(stub)
    from eventlet import tpool
    return tpool.Proxy(_Bounded(stub))


# Held while a node fact read on first use is being found out. Until it is
# known, its cache holds '' -- which reads as "this node cannot" -- so a
# second caller must wait for the first rather than read that. Re-entrant:
# finding out one fact asks for another.
_FIRST_USE = threading.RLock()


# Every stub CriDriver makes on its channel; see CriDriver.__init__ for why
# they are made on first use.
_STUBS = ('runtime_stub', 'image_stub', 'task_stub', 'snapshot_stub',
          'diff_stub', 'content_stub', 'ctrd_image_stub')

# Held while a driver makes its channel, so two first callers make one.
_CONNECT = threading.Lock()


def _sandbox_or_containers(linux, group, field, accounted):
    """A sandbox's figure, or its containers' sum where it keeps none.

    A sandbox normally accounts for everything in it. Some runtimes keep
    no account at that level and say so with zeros -- Kata's sandbox, read
    through containerd, reports every memory field as 0 (usage, available
    and working set together) while each container in it reports its own,
    and a running sandbox cannot have used nothing with nothing to spare.
    There the containers' figures are summed, and the reading says so.
    Neither level answering leaves the figure out rather than zero.

    Answers (value, 'sandbox' | 'containers') or (None, None).
    """
    if linux.HasField(group):
        own = getattr(linux, group)
        if any(getattr(own, f).value for f in accounted):
            return getattr(own, field).value, 'sandbox'
    values = [getattr(getattr(c, group), field).value
              for c in linux.containers
              if c.HasField(group) and getattr(c, group).HasField(field)]
    if not values:
        return None, None
    return sum(values), 'containers'


def _latest_cpu_time(containers):
    """When a sandbox's containers were last read: 0 if none of them was."""
    return max((c.cpu.timestamp for c in containers), default=0)


def _found_out_once(method):
    @functools.wraps(method)
    def locked(self):
        with _FIRST_USE:
            return method(self)
    return locked


def _not_running(rpc_error):
    """Whether the runtime refused an exec because the container has exited.

    containerd answers UNKNOWN with "container is in CONTAINER_EXITED
    state"; as with held output, the words are all there is to go on.
    """
    try:
        details = rpc_error.details() or ''
    except Exception:
        return False
    return 'CONTAINER_EXITED' in details


def _exec_conflict(container_id):
    # The record can still say Running for a moment after the process or
    # the VM died. That is the caller's conflict, not our error: answered
    # as one, it is not logged with its stack and comes back as a 409.
    return exception.Conflict(_(
        'Container %s is not running') % container_id)


#: What a file is, in the bits docker's stat of a path says it with.
_GO_TYPE_BITS = {stat_lib.S_IFDIR: 1 << 31, stat_lib.S_IFLNK: 1 << 27,
                 stat_lib.S_IFIFO: 1 << 25, stat_lib.S_IFSOCK: 1 << 24,
                 stat_lib.S_IFBLK: 1 << 26,
                 stat_lib.S_IFCHR: 1 << 26 | 1 << 21}


def _copy_needs_it_running(copy):
    """A copy asked of a container that has stopped is the caller's conflict.

    The copy is a tar inside the container, so there is nothing to copy
    with once it has stopped -- which docker's own copy, reading the
    filesystem from outside, does not need. Said as that, rather than as
    the runtime's refusal of the exec.
    """
    @functools.wraps(copy)
    def wrapped(self, context, container, *args, **kwargs):
        try:
            return copy(self, context, container, *args, **kwargs)
        except grpc.RpcError as e:
            if not _not_running(e):
                raise
            refused = True
        if refused:
            # Outside the handler, so that the runtime's refusal does not
            # travel with this one: a remote error carries the whole chain
            # to whoever asked, and what reads it finds that sentence.
            raise exception.Conflict(_(
                'Container %s is not running: on this host files are '
                'copied by the container itself, so start it first')
                % container.uuid)
    return wrapped


def _output_still_held(rpc_error):
    """Whether an exec failed only because a child kept its output open.

    containerd says so in the status detail, in the words of its
    drain_exec_sync_io_timeout: the exec process exited and 'io is still
    held by other processes'. The status code is UNKNOWN, which says nothing,
    so the words are all there is to go on.
    """
    try:
        details = rpc_error.details() or ''
    except Exception:
        return False
    return 'io is still held' in details


# DNS_SEARCHES_ANNOTATION carries the resolver search list from whoever created
# the capsule. It is an annotation rather than a field because only the creator
# knows it — for a Kubernetes provider it is derived from the pod's namespace,
# which means nothing here.
DNS_SEARCHES_ANNOTATION = 'kubezun.kubezoo.io/dns-searches'

# DNS_SERVERS_ANNOTATION lets the creator name the resolver, overriding the
# subnet's. A Kubernetes provider needs this: the tenant's own resolver is the
# only one that answers with the names their manifests use, and it is not the
# subnet-wide one.
DNS_SERVERS_ANNOTATION = 'kubezun.kubezoo.io/dns-nameservers'

# MAX_SIZE_LABEL is the snapshot label containerd honours for the size of a
# container's writable layer. It travels as a container annotation: CRI has no
# field for it on Linux -- rootfs_size_in_bytes exists only on
# WindowsContainerResources -- and containerd inherits the
# "containerd.io/snapshot/" annotations onto the snapshot it prepares.
MAX_SIZE_LABEL = 'containerd.io/snapshot/max-size'

# QUOTA_SNAPSHOTTERS are the snapshotters that implement MAX_SIZE_LABEL. Only
# erofs does today, and it does so by allocating a fixed-size filesystem image
# for the layer, so the limit is enforced by the kernel rather than accounted
# after the fact. overlayfs has no size mechanism at all, and devmapper sizes
# every device from one node-wide setting, which is not a per-container quota.
QUOTA_SNAPSHOTTERS = frozenset(['erofs'])

# _MKFS_SIZE_OPTION carries the size of a writable layer that lives in a
# filesystem image, on the mount that makes the image.
_MKFS_SIZE_OPTION = 'X-containerd.mkfs.size='

def _security_context(container):
    """The securityContext this container was created with.

    Carried in the healthcheck column beside the probes, which is where the API
    puts it (capsules.py) — the same column, for the same reason: a new one
    means a migration.

    ⚠️ Not the capsule's annotations keyed by container name, which was the
    first attempt. The API overwrites a capsule container's name with a
    generated one, so the key never matched and every container ran as root
    with a writable root filesystem, silently.
    """
    return driver.security_context_of(container)


#: On a container made without the user it was asked to run as, because
#: its image has no such user: it stands in for the one asked for until
#: the start, which makes that one and is refused.
STANDS_IN = 'zun.openstack.org/stands-in-without'

_NOT_IN_ITS_IMAGE = (reasons.USER_NOT_FOUND, reasons.GROUP_NOT_FOUND)


#: docker's exit codes of a container whose command could not be run.
_EXIT_OF_A_COMMAND_NOT_RUN = {reasons.COMMAND_NOT_FOUND: 127,
                              reasons.COMMAND_DENIED: 126}


def _says_how_it_was_not_run(container, error):
    """Write docker's exit code of a command that could not be run."""
    code = _EXIT_OF_A_COMMAND_NOT_RUN.get(reasons.for_tenant(error, None))
    if code:
        container.exit_code = code
        # What the sync reads to know this run's end is written down.
        container.status_detail = 'exit:%d' % code


def _names_what_its_image_has_not(error):
    """Whether the runtime refused a user or a group the image has not."""
    return reasons.for_tenant(error, None) in _NOT_IN_ITS_IMAGE


def _without_its_user(config):
    """Make of this config that of a stand-in: as its image says to run."""
    context = config.linux.security_context
    for field in ('run_as_user', 'run_as_username', 'run_as_group'):
        context.ClearField(field)
    del context.supplemental_groups[:]
    config.annotations[STANDS_IN] = 'user'


def _apply_user(container, kwargs):
    """Translate the container's `user` onto the CRI's three fields.

    docker writes one string in four shapes -- `uid`, `uid:gid`, `name`
    and `name:group` -- and the CRI splits the same thing across
    run_as_user, run_as_group and run_as_username. A numeric half becomes
    the numeric field; anything else becomes the name, which only the
    image can resolve, and which is why it is carried rather than parsed.

    The CRI has no run_as_groupname, and needs none: the runtime hands
    the name it is given, whole, to the lookup docker uses, which takes
    `user:group` (containerd: GenerateUserString, oci.WithUser). So a
    group that is named goes with the user in run_as_username, whether
    the user is a name or a number. As with docker, one that names its
    group gets that group and not the others the image lists it in.
    """
    if not container.user:
        return
    name, _sep, group = container.user.partition(':')
    if group and not group.isdigit():
        kwargs['run_as_username'] = container.user
        return
    if name.isdigit():
        kwargs['run_as_user'] = api_pb2.Int64Value(value=int(name))
    else:
        kwargs['run_as_username'] = name
    if group:
        kwargs['run_as_group'] = api_pb2.Int64Value(value=int(group))


def _asked(container, field):
    """A create option's value, or None when it was not asked for.

    Typed rather than truthy: only a value of the field's own kind counts,
    so an object that does not carry the field at all (a stand-in, a
    capsule member built before it existed) asks for nothing.
    """
    value = getattr(container, field, None)
    if isinstance(value, bool):
        return value if value else None
    if isinstance(value, (list, tuple, dict)):
        return value or None
    if isinstance(value, int):
        return value
    return None


def _runtime_of(container):
    """The runtime a container of its own is made under."""
    runtime = getattr(container, 'runtime', None)
    return runtime if isinstance(runtime, str) and runtime else (
        CONF.container_runtime)


def _what_runs(container):
    """The CRI's `command` and `args`: docker's entrypoint and command.

    `command` left empty is what makes the runtime use the image's own
    entrypoint, so an override reaches it only when one was asked for. One
    empty word is docker's way of asking for none at all (`--entrypoint
    ''`), which the CRI has no word for: the command is then what runs.
    """
    entrypoint = [str(part) for part in (container.entrypoint or [])]
    command = [str(part) for part in (container.command or [])]
    if entrypoint == ['']:
        return command, []
    return entrypoint, command


def _refuse_what_cri_cannot_carry(container):
    """Refuse the create options this driver has nowhere to put.

    The runtime interface has no field for ulimits, shm_size, init, tmpfs
    or pids_limit. They are carried by a plugin instead (see nri), and
    refused where it is not running rather than dropped: a container that
    asked for a limit or an init and quietly ran without it has nothing to
    tell it so. (extra_hosts has no field either, and is written into the
    hosts file the driver makes for the sandbox.)
    """
    if container.entrypoint == [''] and not container.command:
        raise exception.Invalid(reasons.NO_COMMAND)
    missing = nri.missing(container, _runtime_of(container))
    if missing:
        raise exception.Invalid(_(
            '%(fields)s is not supported on this host: the runtime '
            'interface has no field for it, and nothing here puts '
            '%(options)s into the container in its place.')
            % {'fields': ', '.join(field for field, _o in missing),
               'options': ', '.join(option for _f, option in missing)})
    unset = _unset_variables(container)
    if unset:
        raise exception.Invalid(_(
            'An environment variable without a value (%s) asks for the '
            'image\'s value to be removed, and the runtime interface can '
            'only set variables, not remove them.') % ', '.join(unset))


def _refuse_shm_over_a_volume(container, requested_volumes):
    """Refuse a /dev/shm size beside a volume mounted at /dev/shm.

    The volume is what is there, with the size it was made with. Docker
    drops the size in that case; here it is said.
    """
    if not _asked(container, 'shm_size'):
        return
    volumes = (requested_volumes or {}).get(container.uuid) or []
    if any(getattr(v, 'container_path', None) == '/dev/shm'
           for v in volumes):
        raise exception.Invalid(_(
            'shm_size cannot be asked for beside a volume at /dev/shm: '
            'the volume is what is mounted there, with its own size.'))


def _unset_variables(container):
    """Environment variables given no value: docker's `-e NAME` (1.54)."""
    environment = getattr(container, 'environment', None)
    if not isinstance(environment, dict):
        return []
    return sorted(key for key, value in environment.items() if value is None)


def _supplemental_groups(container):
    """`group_add` as the numbers the runtime interface takes.

    Those given by number. One given by name has no field there; it is
    looked up in the image as the container is made (_named_groups,
    _gids_in_image), as docker looks it up.
    """
    return [int(group) for group in _asked(container, 'group_add') or []
            if str(group).isdigit()]


def _named_groups(container):
    """`group_add` given by name: what the image has to say the number of."""
    try:
        asked = _asked(container, 'group_add') or []
    except exception.ObjectActionError:
        # A record this field was never read into asks for none.
        return []
    return [str(group) for group in asked if not str(group).isdigit()]


def _linux_security_context(container):
    """Build the CRI security context for one container.

    Only what was asked for is set. A field left out means "whatever the
    runtime does by default", which is what an unset securityContext field
    means in Kubernetes too.
    """
    sc = _security_context(container)
    # Processes are the one thing that is set unasked, as a kubelet does. The
    # interface shares them in the pod when nothing is said: PID 1 is then
    # the sandbox's own, every container sees and may signal the others'
    # processes, and a container that kills 1 ends the whole capsule.
    kwargs = {'privileged': container.privileged,
              'namespace_options': api_pb2.NamespaceOption(
                  pid=api_pb2.CONTAINER)}
    # The container's own field first; a capsule's securityContext below
    # is the more specific request of the two and overrides it.
    _apply_user(container, kwargs)
    # API 1.53 fields, before the capsule's securityContext for the same
    # reason as the user.
    if _asked(container, 'read_only'):
        kwargs['readonly_rootfs'] = True
    groups = _supplemental_groups(container)
    if groups:
        kwargs['supplemental_groups'] = groups

    if sc.get('runAsUser') is not None:
        kwargs['run_as_user'] = api_pb2.Int64Value(value=int(sc['runAsUser']))
    if sc.get('runAsGroup') is not None:
        kwargs['run_as_group'] = api_pb2.Int64Value(value=int(sc['runAsGroup']))
    if sc.get('fsGroup') is not None:
        # The other half of fsGroup. Chowning the volume to the group does
        # nothing unless the process is IN that group; a kubelet adds it to
        # the container's supplemental groups, and so does this. Without it
        # the volume mounts, carries the right ownership, and still cannot be
        # written -- from inside the pod that is indistinguishable from a
        # broken volume.
        kwargs['supplemental_groups'] = (
            list(kwargs.get('supplemental_groups') or []) +
            [int(sc['fsGroup'])])
    if sc.get('readOnlyRootFilesystem'):
        kwargs['readonly_rootfs'] = True
    # allowPrivilegeEscalation: false is no_new_privs: true. Named the other way
    # round in each system, which is worth stating rather than trusting.
    if sc.get('allowPrivilegeEscalation') is False:
        kwargs['no_new_privs'] = True

    caps = sc.get('capabilities') or {}
    if caps.get('add') or caps.get('drop'):
        # Second line of defence behind the API's validation: even if a
        # forbidden capability reached the stored spec (a direct DB write, a
        # future regression in the API check), it does not reach the runtime.
        # Dropping is never restricted.
        allowed = {c.upper() for c in CONF.allowed_capabilities}
        add = [c for c in (caps.get('add') or []) if str(c).upper() in allowed]
        dropped = [c for c in (caps.get('add') or []) if str(c).upper() not in allowed]
        if dropped:
            LOG.warning("refusing capabilities %s on container %s; this host "
                        "allows adding only %s",
                        dropped, container.container_id,
                        sorted(allowed) or '(none)')
        kwargs['capabilities'] = api_pb2.Capability(
            add_capabilities=add,
            drop_capabilities=list(caps.get('drop') or []))

    profile = sc.get('seccompProfile')
    if profile:
        kwargs['seccomp'] = _seccomp_profile(profile)

    return api_pb2.LinuxContainerSecurityContext(**kwargs)


def _seccomp_profile(profile):
    kind = profile.get('type')
    if kind == 'RuntimeDefault':
        return api_pb2.SecurityProfile(
            profile_type=api_pb2.SecurityProfile.RuntimeDefault)
    if kind == 'Localhost':
        # Refused at the API; should never arrive. If it does (direct DB
        # write), do not hand the runtime a tenant-named host path -- fall
        # back to the runtime default, the stricter of the two.
        LOG.warning("ignoring unsupported Localhost seccomp profile; "
                    "using the runtime default")
        return api_pb2.SecurityProfile(
            profile_type=api_pb2.SecurityProfile.RuntimeDefault)
    # Unconfined, or anything unrecognised: say so rather than guessing at a
    # stricter profile the workload was not built for.
    return api_pb2.SecurityProfile(
        profile_type=api_pb2.SecurityProfile.Unconfined)


def _annotation_list(subject, key):
    raw = (getattr(subject, 'annotations', None) or {}).get(key)
    if not raw:
        return []
    return [s for s in (part.strip() for part in raw.split(',')) if s]


def _own_list(subject, field):
    """A container's own resolvers, which a capsule does not have.

    The sandbox is built from a capsule on one path and from a container
    on the other, and only the container carries `dns`/`dns_search` -- the
    fields the Container API grew for them. Read from the annotations
    alone, a container's request was accepted and then dropped: the
    tenant asked for a resolver, got no error, and found the host's
    resolv.conf inside their container. Silently honouring nothing is
    worse than refusing, because nothing tells them to look.
    """
    return list(getattr(subject, field, None) or [])


def _dns_searches(subject):
    return (_own_list(subject, 'dns_search')
            or _annotation_list(subject, DNS_SEARCHES_ANNOTATION))


def _sandbox_hostname(subject):
    """The name a sandbox is told to call itself, which is never empty.

    ⚠️ Empty does not make the runtime generate a name. It writes the node's own
    hostname to the sandbox's /etc/hostname and to HOSTNAME in every container
    (containerd internal/cri/server/podsandbox/sandbox_run_linux.go and
    container_create.go), which is right for a kubelet's hostNetwork pod and
    here tells a tenant which machine it is on. Measured: /etc/hostname held
    incus-node-04. With nothing asked for, it gets what docker gives a
    container, the start of its own id.
    """
    return (getattr(subject, 'hostname', None) or
            subject.uuid.replace('-', '')[:12])


def _dns_servers(subject):
    return (_own_list(subject, 'dns')
            or _annotation_list(subject, DNS_SERVERS_ANNOTATION))


def _signal_number(signal_name):
    """Turn what the API was given into a number the task service takes.

    The Container API accepts a signal however the caller wrote it -- SIGTERM,
    TERM, 15 -- because docker-py did. Defaulting to SIGKILL matches the
    docker driver, whose kill with no signal kills.
    """
    if signal_name is None or str(signal_name) in ('None', ''):
        return int(signal.SIGKILL)
    text = str(signal_name).strip().upper()
    if text.isdigit():
        return int(text)
    if not text.startswith('SIG'):
        text = 'SIG' + text
    try:
        return int(getattr(signal, text))
    except AttributeError:
        raise exception.Invalid(_('%s is not a signal this host knows')
                                % signal_name)


def _health_time():
    """Now, as docker writes the times of a healthcheck."""
    return timeutils.utcnow().strftime('%Y-%m-%dT%H:%M:%S.%fZ')


_restart_count = ended.restart_count


#: How much of a failed probe's output is kept: kubelet's own limit
#: (maxReadLength in pkg/probe/exec), so an event built from it reads the
#: same as one kubelet would have recorded.
PROBE_OUTPUT_MAX = 10 * 1024

#: The most a failed probe's output may take once stored. The state sits in
#: the healthcheck column, a 64 KiB TEXT, as JSON, which writes everything
#: outside ASCII as a six-byte escape: 10 KiB of Chinese, or of bytes that
#: are not UTF-8, would be 20 to 60 KiB there, and one kind's output could
#: overflow the row. Three kinds at this size leave room for the rest.
PROBE_OUTPUT_STORED_MAX = 16 * 1024

#: What a probe's failures leave in its state for whoever reports them,
#: per kind. Neither a success nor a restart clears these.
PROBE_HISTORY_SUFFIXES = ('_failed_total', '_last_output',
                          '_last_errored', '_last_failed_at')


def _probe_history(state):
    """The part of a probe state that outlives a restart.

    Everything else -- the consecutive counts, the schedule, whether the
    startup probe passed -- belongs to the container that was replaced.
    Which probe caused a restart is not kept either: the path that
    restarts for a probe says so itself, and any other restart makes it
    stale.
    """
    return {key: value for key, value in (state or {}).items()
            if key.endswith(PROBE_HISTORY_SUFFIXES)}


#: What outlives a run in a member's k8s_lifecycle: a reader that polls would
#: miss a failure that the next attempt cleared.
PULL_FAILURE_KEYS = ('pull_failed_total', 'pull_failed_at', 'pull_error')

#: The hooks of a container, and what its record is called by. Their
#: failures outlive a run as well: the count only grows, and whoever tells
#: one failure from the next does so by the count and the time together.
HOOK_RECORDS = {'preStop': 'pre_stop', 'postStart': 'post_start'}
HOOK_FAILURE_KEYS = tuple(
    name + suffix for name in HOOK_RECORDS.values()
    for suffix in ('_failures', '_failed_at', '_failure'))


def _note_lifecycle(member, restart=False, **facts):
    """Put facts about a capsule member's current run on its record.

    In the healthcheck column beside the probes' state. Times are epoch
    seconds. restart begins a new run, keeping only the pull failures.
    """
    healthcheck = dict(member.healthcheck or {})
    record = dict(healthcheck.get('k8s_lifecycle') or {})
    if restart:
        record = {k: v for k, v in record.items()
                  if k in PULL_FAILURE_KEYS + HOOK_FAILURE_KEYS}
    record.update(facts)
    healthcheck['k8s_lifecycle'] = record
    member.healthcheck = healthcheck


def _restart_record(container):
    """A copy of what a capsule member records of its restarts.

    last_termination: the run that ended last. back_off: the seconds the
    next restart has to wait after the end of the run before it, and
    back_off_at: when that was set. back_off_until: there while the member
    waits. Times are epoch seconds.
    """
    return dict((container.healthcheck or {}).get('k8s_restart') or {})


def _set_restart_record(container, record):
    container.healthcheck = dict(container.healthcheck or {},
                                 k8s_restart=record)


def _in_back_off(record, since, now):
    """Whether a run that ended at `since` is still to be waited for.

    kubelet's rule (client-go flowcontrol.Backoff): a run that ended more
    than twice the longest wait after the last restart was a good one, and
    the count starts over.
    """
    if not record.get('back_off'):
        return False
    if since - record['back_off_at'] > 2 * INIT_BACKOFF_MAX:
        return False
    return now - since < record['back_off']


def _next_back_off(record, since, now):
    """Set what the restart after this one has to wait."""
    last = record.get('back_off')
    if not last or since - record['back_off_at'] > 2 * INIT_BACKOFF_MAX:
        record['back_off'] = INIT_BACKOFF_FIRST
    else:
        record['back_off'] = min(last * 2, INIT_BACKOFF_MAX)
    record['back_off_at'] = now
    record.pop('back_off_until', None)


def _bounded_output(text):
    """text, cut from the end to fit PROBE_OUTPUT_STORED_MAX as JSON.

    Only output well outside ASCII is cut: 10 KiB of ASCII is stored as
    kubelet has it.
    """
    if len(json.dumps(text)) <= PROBE_OUTPUT_STORED_MAX:
        return text
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if len(json.dumps(text[:middle])) <= PROBE_OUTPUT_STORED_MAX:
            low = middle
        else:
            high = middle - 1
    return text[:low]


def _go_duration(seconds):
    """A whole number of seconds as Go's time.Duration prints it."""
    seconds = int(seconds)
    if seconds < 60:
        return '%ds' % seconds
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return '%dm%ds' % (minutes, seconds)
    hours, minutes = divmod(minutes, 60)
    return '%dh%dm%ds' % (hours, minutes, seconds)


def _grpc_error_text(e):
    """A runtime error in the words kubelet would have reported it with."""
    code = getattr(e, 'code', None)
    details = getattr(e, 'details', None)
    if not (callable(code) and callable(details)):
        return str(e)
    name = ''.join(part.capitalize() for part in code().name.split('_'))
    return 'rpc error: code = %s desc = %s' % (name, details())


# The systemd property for each io.max key, for a sandbox on a slice.
SYSTEMD_IO_PROPERTIES = (
    ('rbps', 'IOReadBandwidthMax'),
    ('wbps', 'IOWriteBandwidthMax'),
    ('riops', 'IOReadIOPSMax'),
    ('wiops', 'IOWriteIOPSMax'),
)

# What `systemctl show` reports a slice property as, where that is not the
# name it is set by; the value comes back in other units too.
SYSTEMD_SHOWN_AS = {
    'CPUQuota': 'CPUQuotaPerSecUSec',
    'CPUQuotaPeriodSec': 'CPUQuotaPeriodUSec',
}


def _memory_limit(container):
    """Bytes of memory a container was made with, or None."""
    try:
        limit = float(container.memory)
    except (TypeError, ValueError):
        return None
    return int(limit * 1024 * 1024) if limit > 0 else None


def _runs(member):
    """Whether there is a container of this member to ask to stop."""
    return bool(member.container_id) and member.status == consts.RUNNING


def _hook_of(member, which):
    """The preStop or postStart a capsule's template gave a member."""
    return ((member.healthcheck or {}).get('k8s_hooks') or {}).get(which)


def _name_given(member):
    """What a capsule's template called a member, or what Zun did.

    Zun names the members itself, one name of each on a host. A caller
    knows its container by the name it gave; one that gave none has only
    the name it is shown.
    """
    return member.given_name or member.name


@contextlib.contextmanager
def _failing_names(member):
    """What fails in here is this member's, and is said to be.

    Not a create given up for a delete: nothing failed.
    """
    try:
        yield
    except exception.CapsuleCreateAbandoned:
        raise
    except Exception as e:
        reasons.failed_on(e, _name_given(member))
        raise


class CriDriver(driver.BaseDriver, driver.ContainerDriver,
                driver.CapsuleDriver):
    """Implementation of container drivers for CRI runtime.

    Serves both shapes on one runtime. A capsule is a sandbox holding several
    containers; a container is a sandbox holding one. That is not a trick to
    reuse code -- it is what a container IS under the CRI, which has no
    concept of a container outside a sandbox. So the machinery is the same
    machinery, and what differs is only how many containers go in and who
    asked.

    Which matters beyond tidiness: both shapes then share one containerd, one
    Kata, one set of VMMs and one resource account, instead of a second daemon
    keeping its own images and its own sandboxes beside the first.
    """

    # TODO(hongbin): define a list of capabilities of this driver.
    capabilities = {}

    # Capsules with a delete on its way; see abandon_create(). Empty and
    # immutable until __init__ gives this instance its own.
    _abandoned = frozenset()
    # The time each delete on its way asked for; see hurry_stop(). As above.
    _asked = types.MappingProxyType({})

    def __init__(self):
        super(CriDriver, self).__init__()
        self._abandoned = set()
        # {capsule uuid: its stop under way}, for one asked again to stop
        # with less time.
        self._stopping = {}
        self._asked = {}
        # Filled on first use by _runtime_snapshotters().
        self._snapshotters = None
        # Filled on first use by _can_limit_host_io()/_io_device().
        self._host_io_ok = None
        self._io_dev = None
        # The gRPC channel and its stubs are made on first use (_connect),
        # not here. zun-compute builds its manager, and so this driver, in
        # the parent process and runs it in a worker the service launcher
        # forks. gRPC's fork support is off (zun.monkey_patch), and with it
        # off a process that has touched gRPC at all -- made one channel,
        # without a single call on it -- leaves a forked child that cannot
        # call: every call there, on that channel or on a new one, waits
        # forever. Measured against containerd with grpcio 1.83, on the
        # testbed and in a production pod alike. A compute node whose
        # container driver is this one hung that way in init_containers,
        # before its RPC server started; a node using it only for capsules
        # would have hung the first capsule call.
        # Fork support stays off: it is what made commands zun runs abort.
        # Not making the channel until the worker needs it serves both.
        #: Where the runtime keeps its images, once it has been asked.
        self._image_disk = None
        self.image_drivers = {}
        # Fetching an image has never depended on which runtime will run it,
        # so the image drivers are the same ones every other container driver
        # loads. Only the Container API path uses them; a capsule pulls
        # through the runtime.
        for driver_name in CONF.image_driver_list:
            self.image_drivers[driver_name] = img_driver.load_image_driver(
                driver_name)

    def __getattr__(self, name):
        # Reached only for an attribute the instance does not have yet:
        # a stub before the first call made the channel.
        if name in _STUBS:
            self._connect()
            return self.__dict__[name]
        raise AttributeError("%r object has no attribute %r"
                             % (type(self).__name__, name))

    def _connect(self):
        """Make the channel and the stubs on it, once per driver.

        A stub the instance already has is kept: tests set the ones they
        mean to watch.
        """
        with _CONNECT:
            if all(stub in self.__dict__ for stub in _STUBS):
                return
            kept = {stub: self.__dict__[stub] for stub in _STUBS
                    if stub in self.__dict__}
            self._make_stubs(grpc.insecure_channel(
                CONF.cri_containerd_address,
                options=[('grpc.max_receive_message_length',
                          MAX_RECEIVE_MESSAGE_LENGTH)]))
            self.__dict__.update(kept)

    def _make_stubs(self, channel):
        # Every call on these stubs runs on a native thread. Under eventlet
        # that takes tpool (on native threads it already does, see
        # _off_hub): a gRPC call blocks in C, and the hub does not
        # get the CPU back until the reply arrives, so nothing else in the
        # process runs -- no other request, no periodic task, no heartbeat.
        # Measured: one exec whose command left a child holding its stdout
        # froze the whole service for the two minutes the child lived. The
        # same freeze hides in every slow call; an image pull is the long
        # one. Same device nova uses for libvirt (tpool.Proxy on the
        # connection) -- with one thing nova does not need: gRPC has to be
        # holding real locks, not eventlet's, or the threads deadlock on
        # its channel state (_grpc_on_native_threads, at import). The
        # streaming stubs a commit uses stay direct: a Proxy would return
        # an iterator that blocks the hub on each step, which is the
        # problem again with a different face.
        self.runtime_stub = _off_hub(api_pb2_grpc.RuntimeServiceStub(channel))
        self.image_stub = _off_hub(api_pb2_grpc.ImageServiceStub(channel))
        # containerd's own task service, on the same socket. The CRI is a view
        # of containerd, not the whole of it: pausing a task and sending it a
        # signal exist here and have no CRI call at all. Reaching past the CRI
        # is a deliberate exception, kept to the calls that are only here --
        # anything the CRI does serve is served through the CRI.
        self.task_stub = _off_hub(tasks_pb2_grpc.TasksStub(channel))
        # The snapshot service, for the one thing the CRI cannot say: which
        # host directory holds a container's writable layer. Restart uses it
        # to carry that layer from a dead incarnation into its replacement.
        self.snapshot_stub = _off_hub(
            snapshots_pb2_grpc.SnapshotsStub(channel))
        # The three services a commit needs, all past the CRI, which has no
        # notion of making an image out of a container.
        self.diff_stub = ctrd_diff_pb2_grpc.DiffStub(channel)
        self.content_stub = ctrd_content_pb2_grpc.ContentStub(channel)
        # Named apart from image_stub above: that one is the CRI's, which
        # pulls and lists and removes. This one is containerd's own image
        # store, which is where a commit records what it made -- and
        # giving them the same name cost every container on the node,
        # because pulling then went looking for a call this stub has not
        # got.
        self.ctrd_image_stub = ctrd_images_pb2_grpc.ImagesStub(channel)

    def create_capsule(self, context, capsule, image, requested_networks,
                       requested_volumes):
        """Create a capsule, and leave nothing behind when that fails.

        ⚠️ The sandbox -- a VM under Kata -- and its Neutron port exist before
        the first member container does, so a create that fails on a member
        has already made both. Left in place, they outlive everything that
        could ever remove them: the manager unsets the host of a container it
        could not create, and the API deletes a hostless capsule by dropping
        its rows, without a word to any compute node. Measured: 9 sandboxes
        running for three weeks, each holding a port and an address, none of
        them known to the database. What this makes, it unmakes on its way out.
        """
        try:
            self._create_pod_sandbox(context, capsule, requested_networks)
            # On the record now: init containers can take as long as they
            # like, and a zun-compute restarted meanwhile finds the capsule
            # to pick up by this.
            capsule.save(context)

            self._run_init_members(context, capsule,
                                   lambda member: requested_volumes)

            for container in capsule.containers:
                self._stop_if_abandoned(capsule)
                with _failing_names(container):
                    self._create_container(context, capsule, container,
                                           requested_volumes)
                container.status = consts.RUNNING
                # On the record before the next member can fail: kubezun
                # reads a started_at to tell a member that ran, which a
                # restartPolicy of Never must not run again.
                self._record_start(container)
                container.save(context)
        except Exception as e:
            with excutils.save_and_reraise_exception():
                # Whatever it says, an earlier name included: a sandbox that
                # failed is no container's.
                capsule.failed_container = reasons.failed_container_of(e)
                if isinstance(e, exception.CapsuleCreateAbandoned):
                    self._stop_what_runs_of_abandoned(context, capsule)
                self._undo_create(context, capsule)

        capsule.failed_container = None
        capsule.status = consts.RUNNING
        return capsule

    def abandon_create(self, capsule_uuid):
        """Let a delete interrupt the create it would otherwise queue behind.

        ⚠️ A create holds the capsule's lock while an init container runs, and
        the delete queues for that lock, so an init container that does not
        exit keeps the capsule, its address and a thread of the compute pool
        until the wait times out, once per init container. Held in memory
        rather than read from the record: the create's own save of its task
        state can overwrite the DELETING the API wrote, and this is called
        from the RPC handler, so it does not queue for the pool either.
        """
        self._abandoned.add(capsule_uuid)

    def forget_abandoned(self, capsule_uuid):
        self._abandoned.discard(capsule_uuid)
        if capsule_uuid in self._asked:
            del self._asked[capsule_uuid]

    def _stop_what_runs_of_abandoned(self, context, capsule):
        """Give what runs in a create that was given up its time to stop.

        The delete that gave it up said how long (hurry_stop), and the
        create unmakes what it made before that delete has its turn: left
        to that, an init container in the middle of a migration is killed
        with the sandbox, where a kubelet stops every container that runs.
        Never raises; with no time asked, as it always was.
        """
        grace = self._asked.get(capsule.uuid)
        if grace is None:
            return
        try:
            self._stop_within(capsule, grace, context)
        except Exception as e:
            LOG.warning('What ran in capsule %(uuid)s, whose create was '
                        'given up, was not asked to stop: %(err)s',
                        {'uuid': capsule.uuid, 'err': e})

    def _release_cgroup_of_no_sandbox(self, capsule):
        # Best effort: neither the error that failed the create nor the
        # delete the tenant asked for is to be replaced by this one.
        try:
            self._release_pod_cgroup(capsule)
        except Exception as e:
            LOG.warning('Could not remove the cgroup of %(uuid)s, whose '
                        'sandbox never came up: %(err)s',
                        {'uuid': capsule.uuid, 'err': e})

    def _stop_if_abandoned(self, capsule):
        if capsule.uuid in self._abandoned:
            raise exception.CapsuleCreateAbandoned(capsule=capsule.uuid)

    def _undo_create(self, context, capsule):
        """Remove the sandbox and ports a failed create has already made.

        Each step is attempted on its own: a sandbox that will not go is no
        reason to keep its port, and neither failure is allowed to replace
        the error that got us here -- that one is what the tenant needs to
        read. Whatever was removed is also unrecorded, so the row that is
        about to be saved as ERROR does not point at things that are gone.
        """
        if capsule.container_id:
            try:
                self._delete_sandbox(context, capsule, capsule.container_id)
                capsule.container_id = None
            except Exception as e:
                LOG.error("Could not remove sandbox %(id)s left by the "
                          "failed create of %(uuid)s: %(err)s",
                          {'id': capsule.container_id, 'uuid': capsule.uuid,
                           'err': e})
        else:
            self._release_cgroup_of_no_sandbox(capsule)
        if capsule.addresses:
            try:
                self._delete_neutron_ports(context, capsule)
                capsule.addresses = {}
            except Exception as e:
                LOG.error("Could not release the ports left by the failed "
                          "create of %(uuid)s: %(err)s",
                          {'uuid': capsule.uuid, 'err': e})
        if not capsule.container_id:
            self._release_shares(capsule)

    def _create_pod_sandbox(self, context, capsule, requested_networks,
                            labels=None, attempt=0):
        # On the record: a capsule that named none runs under this node's
        # default, and what it runs under is a fact about it, not a setting
        # a reader should have to know the node's configuration to resolve.
        # Saved with the network below.
        capsule.runtime = capsule.runtime or CONF.container_runtime
        runtime = capsule.runtime
        if runtime == "runc":
            # pass "" to specify the default runtime which is runc
            runtime = ""

        storage_port = self._prepare_shares(context, capsule)
        try:
            dns_servers = self._write_cni_metadata(context, capsule,
                                                   requested_networks,
                                                   storage_port=storage_port)
            # What the creator asked for wins over the subnet's: the subnet
            # serves every capsule on it, while this is the resolver for one
            # capsule's tenant.
            servers = _dns_servers(capsule) or dns_servers
            # Every sandbox this driver makes is stamped with its owner. The
            # orphan sweep reaps only what carries this label and has no row
            # behind it; a sandbox without it is taken for the kubelet's and
            # never touched -- which is what a capsule's sandbox used to be,
            # so no sweep could ever have reached the ones this driver leaked.
            labels = dict(labels or {})
            labels.setdefault(self.OWNER_LABEL, capsule.uuid)
            sandbox_config = self._get_sandbox_config(
                capsule, servers, _dns_searches(capsule), labels=labels,
                dns_options=list(_asked(capsule, 'dns_options') or []),
                attempt=attempt)
            # Before the sandbox exists, the way kubelet orders it: runsc
            # reads the cgroup it boots into to size its sentry, so a ceiling
            # written after the boot enforces without informing.
            self._apply_pod_ceiling(capsule, capsule.runtime
                                    or CONF.container_runtime)
            sandbox_resp = self.runtime_stub.RunPodSandbox(
                api_pb2.RunPodSandboxRequest(
                    config=sandbox_config,
                    runtime_handler=runtime,
                )
            )
        finally:
            # The VM has read it, or there is none to: whatever fails from
            # here on, the key is not left on the node for the next attempt.
            self._forget_share_secrets(capsule)
        LOG.debug("podsandbox is created: %s", sandbox_resp)
        capsule.container_id = sandbox_resp.pod_sandbox_id
        self._apply_host_io_limits(capsule, sandbox_resp.pod_sandbox_id)

    def _apply_host_io_limits(self, subject, sandbox_id):
        """Hold the sandbox to the block IO limits it was created with.

        Written on the host rather than asked of the runtime: the CRI has no
        field for a block IO limit, and the thing worth limiting is what
        reaches the node's disk -- which for a VM runtime is the VMM's own
        traffic, not what the guest thinks it is doing to its virtual one.

        Best effort is not an option here: the compute manager has already
        refused a container asking for a limit this node cannot apply, so
        reaching here and failing means the limit was accepted and dropped.
        It is raised, and the container fails with a reason.
        """
        weight = hostio.io_weight(getattr(subject, 'blkio_weight', None))
        line = None
        device = self._io_device()
        if device:
            line = hostio.io_max_line(device, subject)
        if weight is None and line is None:
            return

        if self._systemd_cgroups(self._runtime_of(subject)):
            # On the sandbox's slice, as properties: a file systemd owns is
            # reset by it (see _apply_pod_ceiling). The slice holds the whole
            # sandbox, which is what the leaf held.
            props = {}
            if weight is not None:
                props['IOWeight'] = str(weight)
            for key, prop in SYSTEMD_IO_PROPERTIES:
                value = getattr(subject, dict(hostio.IO_MAX_FIELDS)[key],
                                None)
                if device and value:
                    props[prop] = '/dev/block/%s %d' % (device, int(value))
            self._set_slice_properties(subject, props, 'block IO limits')
            return

        cgroup = self._sandbox_cgroup(subject, sandbox_id)
        if cgroup is None:
            raise exception.ZunException(_(
                'Could not find the cgroup of sandbox %(id)s, so the block '
                'IO limits it asked for were not applied.')
                % {'id': sandbox_id})
        hostio.enable_io_controller(
            cgroup[len(hostio.CGROUP_ROOT):])
        if weight is not None:
            self._write_cgroup(cgroup, 'io.weight', str(weight))
        if line is not None:
            self._write_cgroup(cgroup, 'io.max', line)
        LOG.info('Sandbox %(id)s held to io.weight=%(w)s io.max=%(m)s',
                 {'id': sandbox_id[:12], 'w': weight, 'm': line})

    def _sandbox_cgroup(self, subject, sandbox_id):
        """Where the sandbox's processes are accounted, on the host.

        The runtime is told a cgroup parent and puts the sandbox under it.
        A VM runtime renames the leaf with a `kata_` prefix -- it manages
        that controller itself, and says so by the name -- so both shapes
        are looked for rather than assumed.
        """
        parent = self._sandbox_cgroup_parent(subject)
        for leaf in ('kata_%s' % sandbox_id, sandbox_id):
            path = os.path.join(hostio.CGROUP_ROOT, parent.strip('/'), leaf)
            if os.path.isdir(path):
                return path
        return None

    @staticmethod
    def _write_cgroup(cgroup, name, value):
        path = os.path.join(cgroup, name)
        try:
            with open(path, 'w') as handle:
                handle.write(value)
        except OSError as e:
            raise exception.ZunException(_(
                'Could not write %(value)s to %(path)s: %(err)s')
                % {'value': value, 'path': path, 'err': e})

    def _get_sandbox_config(self, capsule, dns_servers=None,
                            dns_searches=None, labels=None,
                            dns_options=None, attempt=0):
        config = api_pb2.PodSandboxConfig(
            metadata=api_pb2.PodSandboxMetadata(
                name=capsule.uuid, namespace="default", uid=capsule.uuid,
                attempt=attempt,
            ),
            # The name the workload calls itself by, which is not the name
            # anything else calls it: a container that asked for one and got
            # something else has no error to go on, and whatever it registers
            # itself as is wrong.
            hostname=_sandbox_hostname(capsule),
            # Without a log directory the runtime discards a container's output
            # entirely: there is no stream to attach to after the fact and
            # nothing on disk, so the logs API has nothing to serve.
            log_directory=self._log_directory(),
            # ⚠️ Without a cgroup parent the runtime has nowhere to hang the
            # sandbox's own accounting, and PodSandboxStats -- the only call
            # that carries network counters -- fails outright with "sandbox
            # has no cgroup parent" before it gets as far as reading them
            # (containerd internal/cri/server/podsandbox/sandbox_stats_linux
            # .go, which reads this very field back). Measured: every running
            # sandbox on the node answered that error, and crictl had been
            # warning "cgroup_parent is not set" all along.
            linux=api_pb2.LinuxPodSandboxConfig(
                cgroup_parent=self._sandbox_cgroup_parent(capsule)),
        )
        agg = cri_resources.sandbox_resources(self._member_resources(capsule))
        if agg:
            # The pod-level ceiling, the field kubelet fills for every pod.
            # containerd turns it into the io.kubernetes.cri.sandbox-*
            # annotations that kata sizes its VM by and gVisor sizes its
            # sentry by; without it both read the host's own figures --
            # measured on a runsc sandbox booting with --cpu-num 16
            # --total-memory 31G for a capsule limited to 1 cpu / 256Mi.
            config.linux.resources.CopyFrom(
                api_pb2.LinuxContainerResources(**agg))
        # Not shared between the containers: see _linux_security_context.
        config.linux.security_context.namespace_options.pid = \
            api_pb2.CONTAINER
        if self._has_privileged_member(capsule):
            # containerd refuses a privileged container in a sandbox not
            # marked so ("no privileged container allowed in sandbox"), and
            # kubelet marks the sandbox the same way.
            config.linux.security_context.privileged = True
        if labels:
            # What ties a sandbox back to whoever owns it. A container records
            # its container id, not its sandbox id -- there is one field and
            # the container id has the stronger claim -- so the sandbox has to
            # be findable some other way.
            config.labels.update(labels)
        if dns_servers:
            config.dns_config.servers.extend(dns_servers)
        if dns_searches:
            # Without these a container resolves only fully qualified names.
            # Applications written for Kubernetes routinely use the short form
            # of a service name and rely on the search list to complete it, so
            # leaving it out breaks them in a way that looks like the service
            # is missing rather than like a resolver setting.
            config.dns_config.searches.extend(dns_searches)
        if dns_options:
            config.dns_config.options.extend(dns_options)
        return config

    # Where cgroup v2 lives on every systemd host. A module constant so a
    # test can point it at a scratch directory.
    CGROUP_ROOT = '/sys/fs/cgroup'

    def _apply_pod_ceiling(self, capsule, runtime):
        """Write the pod-level cgroup ceilings -- the job kubelet does.

        Kubernetes enforces a pod's total at the pod cgroup, which kubelet
        itself creates and writes before the runtime is ever called; the
        runtime only files its processes under it. This chain has no
        kubelet, and nothing else writes that cgroup: measured, a runsc
        sandbox for a capsule limited to 1 cpu and 256Mi sat under
        cpu.max=max memory.max=max, and a 512MB allocation inside ran to
        completion. gVisor is the runtime this decides everything for --
        every container process lives inside one sandbox process, so the
        per-container cgroups hold nothing and the pod cgroup is the only
        place a ceiling can bite.

        Only for the runtimes in cri_pod_cgroup_runtimes: those whose every
        process lives in the pod's cgroup and which enforce nothing
        themselves. A VM runtime (kata-*) enforces inside the guest, and
        capping the VMM at the members' sum would starve it -- kubelet
        covers that with RuntimeClass overhead, which this driver has no
        source for.

        Fail closed: a ceiling that was asked for and could not be written
        is the tenant running unlimited, which is the hole this exists to
        close.
        """
        if runtime not in CONF.cri_pod_cgroup_runtimes:
            return
        agg = cri_resources.sandbox_resources(self._member_resources(capsule))
        if not agg:
            return
        path = self.CGROUP_ROOT + self._sandbox_cgroup_parent(capsule)
        writes = {}
        if 'cpu_quota' in agg:
            writes['cpu.max'] = '%d %d' % (agg['cpu_quota'],
                                           agg['cpu_period'])
        if 'memory_limit_in_bytes' in agg:
            writes['memory.max'] = str(agg['memory_limit_in_bytes'])
            # Swap off, the kubelet default: the memory ceiling must not be
            # quietly widened by the host's swap.
            writes['memory.swap.max'] = str(
                agg['memory_swap_limit_in_bytes']
                - agg['memory_limit_in_bytes'])
        if not writes:
            return
        if self._systemd_cgroups(runtime):
            # A slice's files are systemd's: a value written into one by
            # hand is put back to "max" when the slice starts, and again on
            # every daemon-reload -- measured, both. Given as the slice's own
            # properties, before the sandbox exists, it holds from the first
            # process on, the way kubelet's systemd driver does it.
            props = {}
            if 'cpu_quota' in agg:
                props['CPUQuotaPeriodSec'] = '%dus' % agg['cpu_period']
                props['CPUQuota'] = '%.2f%%' % (
                    agg['cpu_quota'] * 100.0 / agg['cpu_period'])
            if 'memory_limit_in_bytes' in agg:
                props['MemoryMax'] = writes['memory.max']
                props['MemorySwapMax'] = writes['memory.swap.max']
            self._set_slice_properties(capsule, props, 'pod ceiling')
            return
        try:
            os.makedirs(path, exist_ok=True)
            for name, value in writes.items():
                with open(os.path.join(path, name), 'w') as f:
                    f.write(value)
        except OSError as e:
            raise exception.ZunException(
                'The pod ceiling for capsule %(uuid)s could not be written '
                'to %(path)s: %(err)s -- refusing to run it unlimited'
                % {'uuid': capsule.uuid, 'path': path, 'err': e})
        LOG.debug('Pod ceiling for %(uuid)s: %(writes)s',
                  {'uuid': capsule.uuid, 'writes': writes})

    @staticmethod
    def _member_resources(capsule):
        """Each member's (cpu, memory) as recorded, for the sandbox ceiling.

        A capsule's members carry the limits; a container created through
        the Container API is its own only member and carries them itself.
        Read defensively: a member list that cannot be loaded here must not
        stop the sandbox from being created -- the ceiling is an
        improvement, not a precondition.
        """
        try:
            members = list(getattr(capsule, 'containers', None) or [])
            members += list(getattr(capsule, 'init_containers', None) or [])
        except Exception:
            members = []
        if not members:
            members = [capsule]
        return [(getattr(m, 'cpu', None), getattr(m, 'memory', None))
                for m in members]

    @staticmethod
    def _has_privileged_member(capsule):
        # Read as _member_resources reads them. A list that cannot be loaded
        # leaves the sandbox unmarked, and containerd then refuses a
        # privileged member: it fails closed.
        try:
            members = list(getattr(capsule, 'containers', None) or [])
            members += list(getattr(capsule, 'init_containers', None) or [])
        except Exception:
            members = []
        return any(getattr(m, 'privileged', None) is True
                   for m in members or [capsule])

    def _sandbox_cgroup_parent(self, capsule):
        """Where this sandbox's own accounting lives on the host.

        One slice per capsule under a shared parent, so a node's capsules are
        countable in one place and one capsule's usage is separable from the
        next. The name is the capsule's uuid because that is what every other
        record of it is keyed by.

        ⚠️ On a kata capsule the numbers under here describe the virtual
        machine -- its vcpu time and the memory the VMM holds -- not what runs
        inside the guest. That is the right figure for a node's accounting and
        the wrong one for a container's, which is why container stats keep
        coming from ContainerStats rather than from here.
        """
        # ⚠️ Absolute, and clean: the runtime hands this straight to the
        # cgroup library, which rejects anything not starting with "/"
        # (cgroup2 VerifyGroupPath) -- and rejects it with "invalid group
        # path", which reads like the path names something that does not
        # exist rather than like a path written the wrong way.
        if self._systemd_cgroups(self._runtime_of(capsule)):
            return self._slice_name(capsule)
        return '/%s/%s' % (CONF.cri_sandbox_cgroup_parent.strip('/'),
                           capsule.uuid)

    @staticmethod
    def _slice_name(capsule):
        """The capsule's slice, a child of cri_sandbox_cgroup_parent.

        systemd reads every "-" in a slice's name as a level of nesting,
        so the uuid's dashes become underscores -- kubelet does the same to
        a pod uid -- and "zun.slice" is the parent of "zun-<uuid>.slice".
        """
        parent = CONF.cri_sandbox_cgroup_parent.strip('/')
        if parent.endswith('.slice'):
            parent = parent[:-len('.slice')]
        return '%s-%s.slice' % (parent, capsule.uuid.replace('-', '_'))

    @staticmethod
    def _runtime_of(subject):
        return getattr(subject, 'runtime', None) or CONF.container_runtime

    def _systemd_cgroups(self, runtime):
        """Whether `runtime` files its cgroups through systemd.

        runc told SystemdCgroup=true takes a cgroup parent only as a systemd
        slice and refuses a path outright ("expected cgroupsPath to be of
        format slice:prefix:name") -- every runc capsule failed to start on a
        node whose containerd is set up for a kubelet with the systemd
        driver. Read from containerd's config, once per runtime: it cannot
        change without restarting containerd. A runtime it does not say
        that for -- a kata one, whose cgroups the shim manages -- keeps the
        path.
        """
        if CONF.cri_cgroup_driver != 'auto':
            return CONF.cri_cgroup_driver == 'systemd'
        known = self.__dict__.setdefault('_systemd_by_runtime', {})
        if runtime in known:
            return known[runtime]
        try:
            resp = self.runtime_stub.Status(
                api_pb2.StatusRequest(verbose=True))
        except grpc.RpcError as e:
            # Not remembered: the next sandbox asks again.
            LOG.warning('Could not read the runtime config, so the cgroups '
                        'of a %(runtime)s sandbox are named as a path: '
                        '%(err)s', {'runtime': runtime, 'err': e})
            return False
        try:
            config = json.loads(resp.info.get('config', '{}'))
            options = (config['containerd']['runtimes'][runtime]
                       .get('options') or {})
            known[runtime] = bool(options.get('SystemdCgroup'))
        except (ValueError, KeyError, TypeError, AttributeError):
            known[runtime] = False
        LOG.info('Runtime %(runtime)s files its cgroups through %(driver)s',
                 {'runtime': runtime,
                  'driver': 'systemd' if known[runtime] else 'cgroupfs'})
        return known[runtime]

    @staticmethod
    def _systemctl(*args):
        # zun-compute runs in a container that shares the host's PID 1 and
        # /run but not its root. systemctl takes that for a chroot and,
        # there, prints "Running in chroot, ignoring command" and exits 0
        # without asking systemd anything. It is the host's systemd that is
        # meant, through its socket under the shared /run.
        return utils.execute('systemctl', *args,
                             env_variables={'SYSTEMD_IGNORE_CHROOT': '1'})

    def _set_slice_properties(self, capsule, props, what):
        """Give the capsule's slice `props`, or fail closed.

        --runtime: they last as long as the node is up, which is as long as
        the sandbox can. The slice need not exist yet; systemd starts it.
        What systemd then reports is checked, not systemctl's exit status:
        a command it ignores exits 0 too.
        """
        if not props:
            return
        name = self._slice_name(capsule)
        args = ['%s=%s' % item for item in sorted(props.items())]
        try:
            self._systemctl('set-property', '--runtime', name, *args)
            shown = {SYSTEMD_SHOWN_AS.get(key, key): key for key in props}
            out, _err = self._systemctl(
                'show', '--property=' + ','.join(sorted(shown)), name)
            missing = self._properties_not_held(props, shown, out)
        except Exception as e:
            raise exception.ZunException(
                'The %(what)s for capsule %(uuid)s could not be set on its '
                'slice: %(err)s -- refusing to run it unlimited'
                % {'what': what, 'uuid': capsule.uuid, 'err': e})
        if missing:
            raise exception.ZunException(
                'The %(what)s for capsule %(uuid)s did not hold on its '
                'slice (%(props)s) -- refusing to run it unlimited'
                % {'what': what, 'uuid': capsule.uuid,
                   'props': ', '.join(missing)})
        LOG.debug('Slice of %(uuid)s: %(props)s',
                  {'uuid': capsule.uuid, 'props': args})

    @staticmethod
    def _properties_not_held(props, shown, out):
        """The properties `systemctl show` output says the slice lacks.

        One set under its own name reads back as given; one shown under
        another name (and unit) need only no longer be unlimited.
        """
        held = dict(line.split('=', 1) for line in out.splitlines()
                    if '=' in line)
        missing = []
        for show_name, key in sorted(shown.items()):
            value = held.get(show_name)
            if show_name == key:
                ok = value == str(props[key])
            else:
                ok = value not in (None, '', 'infinity')
            if not ok:
                missing.append('%s=%s' % (key, value))
        return missing

    def _release_slice(self, owner):
        """Stop the capsule's slice and drop the properties it was given.

        systemd keeps a slice that was given properties after the runtime
        removed everything under it; without this one slice, and one
        drop-in under /run/systemd, would outlive every capsule.
        """
        name = self._slice_name(owner)
        for verb in ('stop', 'revert'):
            try:
                self._systemctl(verb, name)
            except Exception as e:
                LOG.warning('Could not %(cmd)s %(slice)s: %(err)s',
                            {'cmd': verb, 'slice': name, 'err': e})

    @staticmethod
    def _log_directory():
        # Flat rather than a directory per capsule: a container's log is then
        # named by the container alone, so reading it back needs nothing but
        # the container — no lookup from a capsule id, which the object layer
        # has no getter for.
        root = CONF.cri_log_root
        fileutils.ensure_tree(root)
        return root

    @staticmethod
    def _log_path(container):
        # Relative to the sandbox's log directory; the runtime joins the two.
        return '%s.log' % container.uuid

    @staticmethod
    def _vif_of_port(neutron_api, port):
        network = neutron_api.show_network(port['network_id'])['network']
        subnets = {}
        for fixed_ip in port['fixed_ips']:
            subnet_id = fixed_ip['subnet_id']
            subnets[subnet_id] = neutron_api.show_subnet(subnet_id)['subnet']
        vif = os_vif_util.neutron_to_osvif_vif(
            port.get('binding:vif_type'), port, network, subnets)
        return vif, subnets

    def _write_cni_metadata(self, context, capsule, requested_networks,
                            storage_port=None):
        neutron_api = neutron.NeutronAPI(context)
        security_group_ids = utils.get_security_group_ids(
            context, capsule.security_groups, project_id=capsule.project_id)
        names = [requested['network'] for requested in requested_networks]
        if len(set(names)) != len(names):
            raise exception.Invalid(_(
                'A network can be given to a container only once'))
        # The first is the default interface, with the default route and
        # the resolver. Each one after it is an interface of its own, named
        # in the order asked for. On the record as each port is made: what
        # releases the ports of a create that failed reads the addresses.
        ports = []
        for requested_network in requested_networks:
            network_id = requested_network['network']
            addresses, port = neutron_api.create_or_update_port(
                capsule, network_id, requested_network,
                consts.DEVICE_OWNER_ZUN, security_group_ids,
                set_binding_host=True)
            capsule.addresses = dict(capsule.addresses or {},
                                     **{network_id: addresses})
            ports.append(port)

        neutron_api = neutron.NeutronAPI(zun_context.get_admin_context())
        vif_obj, subnets = self._vif_of_port(neutron_api, ports[0])
        state = objects.vif.VIFState(default_vif=vif_obj)
        further = {}
        for index, port in enumerate(ports[1:], 1):
            further['eth%d' % index], _subnets = self._vif_of_port(
                neutron_api, port)
        if further:
            state.additional_vifs = further
        if storage_port:
            # Not in the capsule's addresses: those are the tenant's, and
            # this is neither theirs nor theirs to see.
            if isinstance(storage_port, dict):
                storage_vif, _subnets = self._vif_of_port(neutron_api,
                                                          storage_port)
            else:
                storage_vif = storage_port
            state.additional_vifs = dict(
                further, **{storage_network.IFNAME: storage_vif})
        state_dict = state.obj_to_primitive()
        capsule.cni_metadata = {consts.CNI_METADATA_VIF: state_dict}
        capsule.save(context)

        # The sandbox otherwise inherits the host's resolv.conf, which resolves
        # nothing the tenant network knows about.
        dns_servers = []
        for subnet in subnets.values():
            for nameserver in subnet.get('dns_nameservers') or []:
                if nameserver not in dns_servers:
                    dns_servers.append(nameserver)
        return dns_servers

    def _create_container(self, context, capsule, container,
                          requested_volumes, start=True, attempt=None,
                          instead_of=None, without_user=False):
        """Create one container inside a sandbox, and start it by default.

        A capsule's containers are started as they are made -- a capsule has
        no half-built state to sit in. A container created through the
        Container API does: the caller starts it separately, and only when it
        asked to run. Starting it anyway and stopping it again would boot a
        virtual machine under Kata for no reason.

        instead_of: the container of the runtime this one replaces, whose
        image and disk size it has.

        without_user: make a stand-in that runs as its image says, for one
        whose user the image has not (see create()).
        """
        disk_size = None
        # A container of its own keeps no record: its healthcheck is what its
        # owner asked for, and is shown as such.
        is_member = container is not capsule
        runtime = (container.runtime or capsule.runtime or
                   CONF.container_runtime)
        if is_member:
            image = self._pull_member_image(context, container,
                                            runtime=runtime)
        else:
            image = None
            if instead_of is not None:
                image = self._image_it_was_made_of(instead_of)
                disk_size = self._disk_size_of(instead_of)
            if image is None:
                image = self._pull_image(context, container, runtime=runtime)
        # A pull cannot be interrupted, and can be what a delete came in
        # during. Starting the container now would run what nobody wants any
        # more, on a capsule about to be billed for having started.
        self._stop_if_abandoned(capsule)

        sandbox_config = self._get_sandbox_config(capsule)
        container_config = self._get_container_config(context, capsule, container,
                                                      requested_volumes,
                                                      attempt=attempt,
                                                      image=image,
                                                      disk_size=disk_size)
        named = _named_groups(container)
        if without_user:
            _without_its_user(container_config)
        elif named:
            groups = container_config.linux.security_context.supplemental_groups
            more = self._gids_in_image(container, image, named)
            groups.extend(sorted(set(more) - set(groups)))
        response = self.runtime_stub.CreateContainer(
            api_pb2.CreateContainerRequest(
                pod_sandbox_id=capsule.container_id,
                config=container_config,
                sandbox_config=sandbox_config,
            )
        )

        LOG.debug("container is created: %s", response)
        self._check_the_plugin_saw(container, response.container_id)
        container.container_id = response.container_id
        if container is not capsule and not container.runtime:
            # A member runs in its capsule's sandbox, so under its runtime.
            container.runtime = capsule.runtime
        if is_member:
            _note_lifecycle(container, created_at=time.time())
            record = _restart_record(container)
            if record.pop('back_off_until', None):
                _set_restart_record(container, record)
        container.save(context)

        if not start:
            return

        response = self.runtime_stub.StartContainer(
            api_pb2.StartContainerRequest(
                container_id=container.container_id
            )
        )
        LOG.debug("container is started: %s", response)
        if is_member and _hook_of(container, 'postStart'):
            self._after_it_started(context, capsule, container)

    #: A postStart has no time of its own in a pod either; this is only
    #: where a command that never ends is given up on.
    POST_START_LONGEST = 3600

    def _after_it_started(self, context, capsule, member):
        """Do what a member asked to be done once it has started.

        Here, before its start is put on record and before the next
        member is made, as kubelet holds a container back until its
        postStart is over. A delete does not wait for it: the sandbox's
        stop ends what still runs.

        One that fails has its container stopped, its preStop first, as
        kubelet kills it. What then is the restart policy's: a capsule
        that restarts, and any sidecar, has it run again as a container
        that ended is, with its back-off, and its postStart with it; one
        that does not has failed on this container.
        """
        done = {}

        def given_up():
            return 0 if capsule.uuid in self._abandoned else float('inf')

        def run():
            done['ok'] = self._run_hook(context, member, 'postStart',
                                        self.POST_START_LONGEST,
                                        until=given_up)
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        while thread.is_alive():
            thread.join(0.5)
            self._stop_if_abandoned(capsule)
        self._stop_if_abandoned(capsule)
        if done.get('ok'):
            return
        grace = self._before_it_is_stopped(
            context, member,
            self._time_to_stop_for_probe(capsule, member, None))
        try:
            self.runtime_stub.StopContainer(
                api_pb2.StopContainerRequest(
                    container_id=member.container_id, timeout=grace))
        except grpc.RpcError as e:
            LOG.debug('Container %(id)s, whose postStart failed, did not '
                      'need stopping: %(err)s',
                      {'id': member.container_id, 'err': e})
        if _is_sidecar(member) or self._capsule_restarts(capsule):
            return
        # It ran, and how it ended is its own: without this it reads as a
        # container that was never started.
        try:
            self._record_start(member)
            member.status_detail = None
            self._record_exit(member)
            member.status = consts.STOPPED
            member.save(context)
        except Exception as e:
            LOG.debug('Could not write down how %(uuid)s ended: %(err)s',
                      {'uuid': member.uuid, 'err': e})
        record = (member.healthcheck or {}).get('k8s_lifecycle') or {}
        raise exception.PostStartHookFailed(
            name=_name_given(member),
            why=record.get('post_start_failure') or 'could-not-run')

    def _get_container_config(self, context, capsule, container,
                              requested_volumes, attempt=None,
                              image=None, disk_size=None):
        command, args = _what_runs(container)
        environment = {str(k): str(v) for k, v in
                       (container.environment or {}).items()}
        # The pod's own addresses, where it left marks for them (API 1.87).
        # Only in what is sent: the record keeps the marks.
        marks = getattr(capsule, 'address_placeholders', None)
        if isinstance(marks, dict) and marks:
            said = placeholders.values(marks, capsule.addresses)
            command = [placeholders.fill(part, said) for part in command]
            args = [placeholders.fill(part, said) for part in args]
            environment = {k: placeholders.fill(v, said)
                           for k, v in environment.items()}
        # KeyValue.value is bytes in the v1 runtime API, unlike the
        # v1alpha2 message this code was written against, and protobuf
        # refuses a str for it.
        envs = [api_pb2.KeyValue(key=k, value=v.encode())
                for k, v in environment.items()]
        mounts = []
        if container.uuid in requested_volumes:
            # One that is attached at the start has no connection yet and
            # may be another container's until then. It is left out here and
            # the container is made again with it as it starts (see
            # _left_for_the_start).
            req_volume = [v for v in requested_volumes[container.uuid]
                          if not at_start.waiting(v)]
            mounts = self._get_mounts(
                context, req_volume,
                container.runtime or capsule.runtime or CONF.container_runtime)
        probe_mount = self._probe_helper_mount(container)
        if probe_mount is not None:
            mounts.append(probe_mount)
        working_dir = container.workdir or ""
        labels = container.labels or []

        linux_config = api_pb2.LinuxContainerConfig(
            security_context=_linux_security_context(container),
            resources=cri_resources.linux_resources(
                container.cpu, container.memory, container.swap),
        )
        oom_score_adj = _asked(container, 'oom_score_adj')
        if oom_score_adj is not None:
            linux_config.resources.oom_score_adj = int(oom_score_adj)
        self._add_hosts_mount(capsule, mounts,
                              linux_config.security_context.readonly_rootfs)

        # The attempt number is what distinguishes one incarnation of a
        # container from the next, both in the runtime's own naming and in what
        # crictl shows, so a restarted container does not look like the
        # original still running.
        if attempt is None:
            attempt = _restart_count(container)

        return api_pb2.ContainerConfig(
            metadata=api_pb2.ContainerMetadata(name=container.name,
                                               attempt=attempt),
            image=api_pb2.ImageSpec(image=image or container.image),
            command=command,
            tty=container.tty,
            stdin=container.interactive,
            # A container of its own that takes input without a terminal
            # reads it to its end: `tar cf - . | docker run -i image tar
            # xf -`. The runtime ends the container's input when its first
            # client's ends only when told so here; without it `cat` never
            # saw the end of what was piped in. A capsule's member says
            # this for itself (stdinOnce) and is left as it was.
            stdin_once=bool(capsule is container and container.interactive
                            and not container.tty),
            args=args,
            envs=envs,
            working_dir=working_dir,
            labels=labels,
            mounts=mounts,
            linux=linux_config,
            log_path=self._log_path(container),
            annotations=dict(self._snapshot_annotations(
                                 container, disk_size, capsule),
                             **nri.annotations(container)),
        )

    def _check_the_plugin_saw(self, container, container_id):
        """Keep a container only if what it asked of the plugin was done.

        The plugin was there when the create was accepted; nothing makes
        the runtime wait for it if it has gone since, and the container is
        then made without a word. The plugin writes what it did into the
        specification, which the runtime shows, so that is what is read.
        The container has not been started yet.
        """
        asked = nri.features(container)
        if not asked:
            return
        applied = None
        try:
            status = self.runtime_stub.ContainerStatus(
                api_pb2.ContainerStatusRequest(container_id=container_id,
                                               verbose=True))
            spec = json.loads(status.info['info'])['runtimeSpec']
            applied = (spec.get('annotations') or {}).get(nri.APPLIED)
        except (grpc.RpcError, ValueError, KeyError, TypeError) as e:
            LOG.warning('Could not read the specification of container '
                        '%s: %s', container_id, e)
        if applied == ','.join(asked):
            return
        try:
            self.runtime_stub.RemoveContainer(
                api_pb2.RemoveContainerRequest(container_id=container_id))
        except grpc.RpcError as e:
            LOG.warning('Could not remove container %s: %s',
                        container_id, e)
        options = ', '.join(option for field, _f, option in nri.OPTIONS
                            if _f in asked)
        raise exception.ZunException(_(
            'The container was made without %(options)s (the '
            'specification says "%(applied)s" was applied), so it was '
            'removed rather than started without them. The zun-nri '
            'plugin on this host may have stopped.')
            % {'options': options, 'applied': applied or ''})

    def show_logs(self, context, container, stdout=True, stderr=True,
                  timestamps=False, tail='all', since=None, apart=False):
        """Read a capsule container's logs from the file the runtime writes.

        With `apart`, as [[stream, data], ...] in the order written rather
        than one text (1.78): the file names the stream on every line.

        The runtime has no API to read them back — it only writes the file it
        was told to — so this parses the CRI log format directly:

            <RFC3339Nano> <stdout|stderr> <P|F> <line>

        A partial line (P) is a line the runtime split because it was longer
        than its buffer; joining those back is what stops a long log line from
        arriving as several.

        Every file still kept is read, oldest first: asking for the last
        lines just after a rotation should not answer with almost nothing.
        """
        paths = logfiles.oldest_first(CONF.cri_log_root, container.uuid)
        if not paths and logfiles.cleared(CONF.cri_log_root,
                                          container.uuid):
            # Not the same as having printed nothing (trim_logs).
            raise exception.LogsRemoved(container=container.uuid)
        if not paths:
            # A container that has not started yet has no file, and empty
            # output says that better than an error would. Logged because the
            # other way to reach this is a request that landed on the wrong
            # node, which otherwise looks exactly like a container that printed
            # nothing.
            LOG.info("No log file in %s for container %s",
                     CONF.cri_log_root, container.uuid)
            return [] if apart else b''

        try:
            tail = int(tail)
        except (TypeError, ValueError):
            tail = None
        since = self._parse_since(since)

        lines = []
        partial = []
        partial_stamp = b''
        last_stream = 'stdout'
        for path in paths:
            try:
                fd = open(path, 'rb')
            except FileNotFoundError:
                # Rotated out, or deleted, since the listing above.
                continue
            with fd:
                for raw in fd:
                    parsed = self._parse_log_line(raw)
                    if parsed is None:
                        continue
                    stamp, stream, is_partial, text = parsed
                    if stream == 'stdout' and not stdout:
                        continue
                    if stream == 'stderr' and not stderr:
                        continue
                    if (since is not None and stamp is not None and
                            stamp < since):
                        continue
                    if is_partial:
                        # The runtime ends every record with a newline, the
                        # ones that split a line too: kept, it would come back
                        # as two lines, the second with no timestamp.
                        partial.append(text.rstrip(b'\n'))
                        partial_stamp = raw.split(b' ', 1)[0]
                        last_stream = stream
                        continue
                    partial.append(text)
                    line = b''.join(partial)
                    partial = []
                    if timestamps and stamp is not None:
                        line = raw.split(b' ', 1)[0] + b' ' + line
                    lines.append((stream, line))
                    last_stream = stream
        if partial:
            # The rest of it has not been written yet.
            line = b''.join(partial) + b'\n'
            if timestamps:
                line = partial_stamp + b' ' + line
            lines.append((last_stream, line))

        if tail is not None and tail >= 0:
            lines = lines[-tail:] if tail else []
        if apart:
            return pieces.gathered(lines)
        return b''.join(line for _stream, line in lines)

    def rotate_logs(self):
        """Move aside every log that has grown past the limit.

        Whether or not its container is running now: one that writes and dies
        between two looks is never seen running, and it appends to the same
        file each time it comes back. Only a running one has a writer to tell.

        Bounded between looks, not at every byte: a container can write past
        the limit for as long as the interval between two of these.
        """
        limit = CONF.cri_log_max_size * units.Mi
        if limit <= 0:
            return
        root = CONF.cri_log_root
        wanted = logfiles.oversized(root, limit)
        if not wanted:
            return
        # Only now: the runtime has no way to ask for a container by its log
        # path, and on most looks nothing has reached the limit.
        running, complete = self._running_by_log(root)
        for uuid in wanted & set(running):
            self._rotate_log(root, uuid, running[uuid])
        idle = wanted - set(running)
        if not complete or not idle:
            # Not knowing whether it runs is not knowing it does not: moved
            # aside with a writer and nobody to tell it, a file is written on
            # with no name a later look would find.
            return
        moved = set()
        for uuid in idle:
            if self._push_log(root, uuid):
                moved.add(uuid)
        # One may have started since the listing, holding what was just moved.
        # Starting after this point it opens the path afresh, which is fine.
        running, _complete = self._running_by_log(root)
        for uuid in moved & set(running):
            self._reopen_log(root, uuid, running[uuid])

    def _running_by_log(self, root):
        """Running containers by the uuid in their log path, and if all known.
        """
        found = {}
        complete = True
        listed = self.runtime_stub.ListContainers(
            api_pb2.ListContainersRequest(filter=api_pb2.ContainerFilter(
                state=api_pb2.ContainerStateValue(
                    state=api_pb2.CONTAINER_RUNNING))))
        for item in listed.containers:
            try:
                status = self.runtime_stub.ContainerStatus(
                    api_pb2.ContainerStatusRequest(
                        container_id=item.id)).status
            except grpc.RpcError as e:
                complete = False
                LOG.debug('No status for container %(id)s: %(err)s',
                          {'id': item.id, 'err': e})
                continue
            uuid = logfiles.uuid_of(root, status.log_path)
            if uuid:
                found[uuid] = item.id
        return found, complete

    def _push_log(self, root, uuid):
        try:
            logfiles.push(root, uuid, CONF.cri_log_max_files)
            return True
        except OSError as e:
            LOG.warning('Could not rotate the log of %(uuid)s: %(err)s',
                        {'uuid': uuid, 'err': e})
            return False

    def _rotate_log(self, root, uuid, container_id):
        if self._push_log(root, uuid):
            self._reopen_log(root, uuid, container_id)

    def _reopen_log(self, root, uuid, container_id):
        try:
            self.runtime_stub.ReopenContainerLog(
                api_pb2.ReopenContainerLogRequest(container_id=container_id))
        except grpc.RpcError as e:
            # Still writing to what was just renamed, so it goes back under
            # the name a reader looks for; the next look tries again.
            LOG.warning('The runtime would not reopen the log of %(uuid)s: '
                        '%(err)s', {'uuid': uuid, 'err': e})
            logfiles.pop(root, uuid)

    @staticmethod
    def _parse_log_line(raw):
        """Split one CRI log line, or None if it is not one."""
        parts = raw.split(b' ', 3)
        if len(parts) < 4:
            return None
        stamp_raw, stream, tag, text = parts
        try:
            stamp = timeutils.parse_isotime(stamp_raw.decode())
        except (ValueError, UnicodeDecodeError):
            stamp = None
        return stamp, stream.decode(errors='replace'), tag.startswith(b'P'), text

    @staticmethod
    def _parse_since(since):
        if since is None or since == 'None':
            return None
        try:
            return datetime.datetime.fromtimestamp(
                int(since), tz=datetime.timezone.utc)
        except (TypeError, ValueError):
            pass
        try:
            return timeutils.parse_isotime(since)
        except ValueError:
            raise exception.InvalidValue(
                _('since must be an epoch second or an ISO 8601 time'))

    def _pull_image(self, context, container, on_found=None, runtime=None):
        """Pull a container's image. Returns what the node knows it by.

        Through the tenant's project in Harbor, when there is one.
        on_found: called before the pull, with whether the tenant has the
        image already.
        runtime: the one the container is to run under (see _pull_handler).
        """
        on_found = on_found or (lambda present: None)
        try:
            images = image_cache.for_container(container)
            if images is None:
                ref, auth = container.image, self._pull_auth(container)
                on_found(False)
                with image_guard.pulling(self, container.project_id, ref):
                    self._pull_image_ref(ref, auth, runtime)
                return ref
            with images.locate(
                    container, image_cache.registry_of(container)) as found:
                on_found(found.present)
                with image_guard.pulling(
                        self, container.project_id, found.ref, found.size,
                        room=image_guard.room(container)) as packed:
                    self._pull_image_ref(found.ref, api_pb2.AuthConfig(
                        username=found.username, password=found.password,
                        server_address='https://' + found.host), runtime)
                # For the container made of it next (_snapshot_annotations).
                image_guard.note_packed(container, packed)
            return found.ref
        except (exception.ImageNotFound, exception.ImagePullRefused):
            raise
        except (grpc.RpcError, exception.ZunException) as e:
            # ⚠️ Says it was a pull. A call that ran out of time, or whose
            # runtime went away, does not: read by itself it became "could
            # not be created", which kubezun does not try again.
            raise exception.ZunException(
                _('failed to pull image %(ref)s: %(err)s')
                % {'ref': container.image, 'err': e}) from e

    def _pull_member_image(self, context, member, runtime=None):
        """Pull a capsule member's image, and record how that went.

        Returns what the node knows the image by.
        """
        started = time.time()
        present = None

        def on_found(was_present):
            nonlocal present
            present = was_present
            # Said of every image: one the tenant has waits for its turn
            # too, and who reads this has to see the node at work.
            _note_lifecycle(member, pull_queued_at=started)
            if not present:
                _note_lifecycle(member, pulling_at=started)
            # Before the pull: one that takes minutes is what an owner
            # wonders about while it lasts.
            self._save_lifecycle(context, member)

        _note_lifecycle(member, restart=True)
        try:
            ref = self._pull_image(context, member,
                                   on_found=on_found, runtime=runtime)
        except Exception as e:
            if present is None and (
                    member.image_pull_policy or '').lower() != 'never':
                # Looked for in vain. With Never nobody looked.
                _note_lifecycle(member, pulling_at=started)
            record = member.healthcheck['k8s_lifecycle']
            _note_lifecycle(
                member,
                pull_failed_total=(record.get('pull_failed_total') or 0) + 1,
                pull_failed_at=time.time(),
                # Never the error itself, which names this node's resolver.
                pull_error=str(reasons.for_tenant(
                    e, reasons.IMAGE_NOT_PULLED)))
            self._save_lifecycle(context, member)
            raise
        # As of a kubelet, which does not say it pulled what was present.
        _note_lifecycle(member, **{
            'present_at' if present else 'pulled_at': time.time()})
        size = self._image_size(ref)
        if size:
            _note_lifecycle(member, image_size=size)
        self._save_lifecycle(context, member)
        return ref

    def _save_lifecycle(self, context, member):
        self._save_record(context, member, 'k8s_lifecycle')

    def _save_record(self, context, member, key):
        """Write one record in a member's healthcheck, and nothing else of it.

        ⚠️ Not member.save(): a restart raises the tally on the member before
        it pulls, and drops it again by failing. Saved here, every failed
        pull would count as a restart, and use up the retries of on-failure.
        Never raises: a record is not worth a container.
        """
        try:
            row = objects.Container.get_container_any_type(context,
                                                           member.uuid)
            row.healthcheck = dict(row.healthcheck or {},
                                   **{key: member.healthcheck[key]})
            row.save(context)
        except Exception as e:
            LOG.warning('Could not save %(key)s of %(uuid)s: %(err)s',
                        {'key': key, 'uuid': member.uuid, 'err': e})

    def _note_termination(self, member, probe=None):
        """Record how the member's current run ended. Returns the record.

        As kubelet reports it under lastState. probe names the probe it was
        stopped for, when one was.
        """
        record = _restart_record(member)
        last = record.get('last_termination') or {}
        if last.get('container_id') != member.container_id:
            last = {'container_id': member.container_id}
            try:
                st = self.runtime_stub.ContainerStatus(
                    api_pb2.ContainerStatusRequest(
                        container_id=member.container_id)).status
                last['exit_code'] = int(st.exit_code)
                last['reason'] = str(st.reason)
                if st.started_at:
                    last['started_at'] = st.started_at / 1e9
                if st.finished_at:
                    last['finished_at'] = st.finished_at / 1e9
            except Exception as e:
                LOG.debug('Could not read how %(id)s ended: %(err)s',
                          {'id': member.container_id, 'err': e})
        if probe:
            last['probe'] = probe
        record['last_termination'] = last
        _set_restart_record(member, record)
        return record

    def _must_wait(self, context, member):
        """Whether a member that ended is to stay down a while longer.

        When not, what the restart after this one has to wait is set, and
        saved before this one is tried: a restart that fails counts too.
        """
        before = _restart_record(member)
        record = self._note_termination(member)
        now = time.time()
        since = (record['last_termination'].get('finished_at') or
                 record.get('back_off_at') or now)
        waits = _in_back_off(record, since, now)
        if waits:
            record['back_off_until'] = since + record['back_off']
        else:
            _next_back_off(record, since, now)
        _set_restart_record(member, record)
        if record != before:
            self._save_record(context, member, 'k8s_restart')
        return waits

    def _wait_after_failure(self, context, member):
        """Have a restart that failed tried again once its back-off is over."""
        record = _restart_record(member)
        since = ((record.get('last_termination') or {}).get('finished_at') or
                 record['back_off_at'])
        record['back_off_until'] = since + record['back_off']
        _set_restart_record(member, record)
        self._save_record(context, member, 'k8s_restart')

    def _image_size(self, ref):
        """The size of an image in bytes, as kubelet reports it, or None."""
        try:
            response = self.image_stub.ImageStatus(
                api_pb2.ImageStatusRequest(image=api_pb2.ImageSpec(image=ref)))
            return int(response.image.size) or None
        except Exception as e:
            LOG.debug('Could not read the size of %(ref)s: %(err)s',
                      {'ref': ref, 'err': e})
            return None

    @classmethod
    def _pull_auth(cls, container):
        """The credential to pull a container's image with, or None."""
        registry = image_cache.registry_of(container)
        if registry is None:
            return None
        return api_pb2.AuthConfig(
            username=registry.username, password=registry.password or '',
            # ⚠️ As a URL: containerd compares its host, and reads none out
            # of a bare name. It keeps the credential from a mirror.
            server_address='https://' + utils.registry_host(registry.domain))

    def _pull_handler(self, runtime=None):
        """The runtime handler to name in a pull, or '' to name none.

        ⚠️ A runtime can have a snapshotter of its own, and a pull that
        does not say which runtime the image is for unpacks it into the
        default one. The runtime then unpacks it again as the container is
        made, and on that path containerd can lose what a layer deletes:
        measured with the erofs snapshotter and the walking differ, where
        a file a later layer removed was back in the container, and
        nothing said so.

        Named only when the runtime reports it. containerd refuses a pull
        that names a handler it does not have, and one that reports none
        is left to do what it always did.
        """
        name = runtime or CONF.container_runtime
        if not name:
            return ''
        try:
            status = self.runtime_stub.Status(api_pb2.StatusRequest())
        except grpc.RpcError as e:
            LOG.debug('Could not ask for the runtime handlers before a '
                      'pull: %s', e)
            return ''
        reported = {h.name for h in status.runtime_handlers}
        return name if name in reported else ''

    def _pull_image_ref(self, ref, auth=None, runtime=None):
        response = self.image_stub.PullImage(
            api_pb2.PullImageRequest(
                image=api_pb2.ImageSpec(
                    image=ref, runtime_handler=self._pull_handler(runtime)),
                auth=auth,
                # ⚠️ Empty, and needed: containerd before 2026-11 ignores
                # the handler of a pull that brings no sandbox config, and
                # what _pull_handler is there to prevent happened (measured
                # with 24c3b8d5b).
                sandbox_config=api_pb2.PodSandboxConfig()))
        LOG.debug("image is pulled: %s", response)

    def _probe_helper_mount(self, container):
        """Mount the probe helper for a container that has probes.

        A probe has to run inside the container: nothing outside reaches it,
        because the address is on the tenant network and lives inside the VM
        rather than in the sandbox's namespace on this host. So a rewritten
        httpGet becomes an exec, and an exec needs something to execute --
        which a distroless image does not have. No shell, no curl, no wget.

        Mounting the helper from this host rather than building it into the
        image or shipping it inside each capsule keeps it out of the tenant's
        way entirely: the image is untouched, the capsule carries nothing, and
        the tool is versioned with the compute node.

        Read-only, and only for containers that actually declare a probe --
        every mount is a virtiofs device to a Kata guest, so one nobody uses is
        a device nobody uses.
        """
        if not CONF.probe_helper_path:
            return None
        probes = (container.healthcheck or {}).get('k8s_probes') or {}
        # A hook as well: its caller rewrites an httpGet into the helper as
        # it does a probe's.
        hooks = (container.healthcheck or {}).get('k8s_hooks') or {}
        if not probes and not hooks:
            return None
        try:
            # Empty is missing too: the chart's hostPath is created empty on
            # a node the helper was never put on, and mounting that would
            # fail every probe without a word here.
            present = bool(os.listdir(CONF.probe_helper_path))
        except OSError:
            present = False
        if not present:
            # Said loudly and once per container rather than failing the
            # create: a node missing the helper still runs everything whose
            # probes are plain exec, and a create refused here would read to
            # the tenant as their image being wrong.
            LOG.warning("probe_helper_path %s is missing or empty on this "
                        "host; containers with httpGet or tcpSocket probes "
                        "will fail them until the helper is there",
                        CONF.probe_helper_path)
            return None
        return api_pb2.Mount(container_path=CONF.probe_helper_mount,
                             host_path=CONF.probe_helper_path,
                             readonly=True)

    @staticmethod
    def _add_hosts_mount(subject, mounts, readonly):
        # A volume asked for at the path is what was asked for. Readonly as
        # the runtime's own mount of it would be.
        if any(m.container_path == hostsfile.CONTAINER_PATH for m in mounts):
            return
        # A failure is raised rather than passed over: going on would give
        # this container the node's own file.
        try:
            path = hostsfile.write(
                CONF.cri_hosts_root, subject.uuid, _sandbox_hostname(subject),
                hostsfile.own_addresses(subject.addresses),
                _asked(subject, 'extra_hosts'))
        except ValueError as e:
            raise exception.Invalid(_('--add-host: %s') % e)
        mounts.append(api_pb2.Mount(container_path=hostsfile.CONTAINER_PATH,
                                    host_path=path, readonly=readonly))

    def uses_block_passthrough(self, container, volume_mapping):
        """A Cinder volume under a runtime that takes it into its VM.

        A volume the node has mounted stays as it is until it is attached
        anew.
        """
        return (volume_mapping.volume_provider == 'cinder' and
                (container.runtime or CONF.container_runtime) in
                CONF.volume.guest_volume_runtimes and
                not self._get_volume_driver(volume_mapping).is_node_mounted(
                    None, volume_mapping))

    def attach_volume(self, context, volume_mapping, container=None):
        if (volume_mapping.volume_provider == 'nfs' and
                container is not None and
                self._is_sandboxed_share(container, volume_mapping)):
            self._get_volume_driver(volume_mapping).attach(
                context, volume_mapping, in_guest=True)
            return
        if (volume_mapping.volume_provider == 'nfs' and
                getattr(container, 'container_type', None) ==
                consts.TYPE_CONTAINER):
            # A capsule's can be mounted on the node, where the node is
            # the tenant's own. A container of its own has no such node.
            raise exception.VolumeNotPrepared(_(
                'A share is mounted by the virtual machine of its '
                'container: the %s runtime has none, or this host has no '
                'network for one to reach the file server by')
                % (container.runtime or CONF.container_runtime))
        super(CriDriver, self).attach_volume(context, volume_mapping,
                                             container=container)

    def _is_sandboxed_share(self, container, volume_mapping):
        """An nfs volume that the container's VM mounts itself."""
        return (storage_network.enabled(
                    container.runtime or CONF.container_runtime) and
                not self._get_volume_driver(volume_mapping).is_node_mounted(
                    None, volume_mapping))

    def _prepare_shares(self, context, capsule):
        """Let the capsule's VM reach the shares it is to mount.

        Returns its port on the storage network, or None when it has no such
        share. The mounts are registered for the sandbox, not left to the
        containers: one that fails then fails the sandbox, before an init
        container has run that must not run twice.
        """
        if not storage_network.enabled(capsule.runtime):
            return None
        # A container created through the Container API is its own only member.
        members = (list(getattr(capsule, 'init_containers', None) or []) +
                   list(getattr(capsule, 'containers', None) or [])
                   ) or [capsule]
        volmaps = [
            volmap
            for member in members
            for volmap in objects.VolumeMapping.list_by_container(
                context, member.uuid)
            if volmap.volume_provider == 'nfs' and
            self._is_sandboxed_share(capsule, volmap)]
        if not volmaps:
            return None

        shares = set()
        sources = []
        for volmap in volmaps:
            volume_driver = self._get_volume_driver(volmap)
            shares.add(volume_driver.share_id(volmap))
            sources.append(volume_driver.guest_mount(context, volmap))
        if storage_link.enabled():
            # The node's own link, and the server goes by the certificate.
            port = storage_link.vif(capsule)
        else:
            port = storage_network.ensure_port(capsule)
        metadata = None
        if storage_tls.enabled():
            # The server goes by the certificate: the address is granted
            # nothing. That a share is the project's own was checked as the
            # volume was attached.
            metadata = storage_tls.issue(context, capsule.project_id,
                                         capsule.uuid, shares)
        else:
            for share_id in sorted(shares):
                storage_network.grant(context, port, share_id)
        storage_network.register_sandbox(capsule.uuid, sources,
                                         metadata=metadata)
        return port

    def _forget_share_secrets(self, capsule):
        """Take the VM's key off the node, the VM having it.

        ⚠️ Never raises: the capsule runs.
        """
        if not storage_tls.enabled():
            return
        try:
            storage_network.forget_sandbox_metadata(
                capsule.uuid, keep=storage_tls.KEPT)
        except Exception as e:
            LOG.error('Could not remove the storage key of capsule %(uuid)s '
                      'from the node: %(err)s',
                      {'uuid': capsule.uuid, 'err': e})

    def renew_share_certificate(self, capsule):
        """Give the capsule's VM a new client certificate if one is due.

        Returns how long the one it then has is good for, or None if it
        has none. Raises if one was due and the VM did not get it.
        """
        if not storage_tls.enabled():
            return None
        metadata = storage_network.sandbox_metadata(capsule.uuid)
        request = metadata.get(storage_tls.REQUEST)
        expires = metadata.get(storage_tls.EXPIRES)
        if not request or not expires:
            return None
        if not storage_tls.due(expires):
            return storage_tls.remaining(expires)
        try:
            cert, renewed = storage_tls.renew(
                capsule.project_id, request,
                metadata.get(storage_tls.RULES))
            guest_volume.update_storage_tls(capsule.container_id, cert)
        except Exception as e:
            raise exception.ZunException(_(
                'The storage certificate of capsule %(uuid)s runs out '
                '%(expires)s and was not renewed: %(err)s') % {
                    'uuid': capsule.uuid, 'expires': expires, 'err': e})
        # The VM has it. If this is lost, it is given another next time.
        storage_network.update_sandbox_metadata(
            capsule.uuid, {storage_tls.EXPIRES: renewed})
        LOG.info('Capsule %(uuid)s has a new storage certificate, good '
                 'until %(expires)s', {'uuid': capsule.uuid,
                                       'expires': renewed})
        return storage_tls.remaining(renewed)

    def _release_shares(self, capsule):
        """Give back what _prepare_shares took, the VM being gone.

        ⚠️ Never raises. A port left behind goes with the sweep.
        """
        if not storage_network.configured():
            return
        storage_network.unregister_sandbox(capsule.uuid)
        if not CONF.volume.storage_network:
            return
        try:
            storage_network.release(capsule.uuid)
        except Exception as e:
            LOG.warning('Could not release the storage port of capsule '
                        '%(uuid)s yet: %(err)s',
                        {'uuid': capsule.uuid, 'err': e})

    def _get_mounts(self, context, volmaps, runtime):
        """Where each volume is on the node, or what stands for it there.

        ⚠️ Asked again for every container that is made, one that takes the
        place of another included: what stands for a volume is on tmpfs, and
        a node that restarted has none of it.
        """
        in_guest = runtime in CONF.volume.guest_volume_runtimes
        mounts = []
        for volume in volmaps:
            volume_driver = self._get_volume_driver(volume)
            source, destination = None, volume.container_path
            if in_guest and hasattr(volume_driver, 'guest_mount'):
                source = volume_driver.guest_mount(context, volume)
            if source is None:
                if getattr(volume, 'sub_path', None):
                    # ⚠️ Never joined to a path on the node: the tenant has
                    # the run of the volume, and a link in it can name any
                    # file of the node's.
                    raise exception.VolumeNotPrepared(_(
                        'A subPath cannot be mounted from this volume on '
                        'this host.'))
                source, destination = volume_driver.bind_mount(context,
                                                               volume)
            mounts.append(api_pb2.Mount(
                container_path=destination, host_path=source,
                readonly=bool(getattr(volume, 'read_only', False))))
        return mounts

    def _run_init_members(self, context, capsule, volumes_of):
        """Run the init containers in order, the way kubelet starts a pod.

        A plain init container has to exit successfully before the next
        member starts. A sidecar only has to have started, and goes on
        running beside everything after it.
        """
        sidecars = []
        for member in capsule.init_containers:
            self._stop_if_abandoned(capsule)
            with _failing_names(member):
                if _is_sidecar(member):
                    self._start_sidecar(context, capsule, member, volumes_of,
                                        sidecars)
                    sidecars.append(member)
                else:
                    self._run_init_container(context, capsule, member,
                                             volumes_of, sidecars)
        if ((capsule.status_reason or capsule.failed_container) and
                capsule.status != consts.REBUILDING):
            # What was said about a failure that has since been retried away,
            # and of which container. A rebuild has its containers still to
            # make, and says so itself once they run: cleared here, the
            # reason of a rebuild that fails there every time would go and
            # come back with every attempt.
            capsule.status_reason = None
            capsule.failed_container = None
            capsule.save(context)

    def _run_init_container(self, context, capsule, member, volumes_of,
                            sidecars):
        """Run one init container until it succeeds, as restartPolicy says.

        Never ends the create at the first failure. OnFailure and Always run
        it again with kubelet's back-off, for as long as it takes: the capsule
        stays Creating with the failure in its status reason, and a delete
        interrupts the wait. ⚠️ Giving up instead reads as a failed pod to a
        Deployment, which makes another one straight away, and that one fails
        the same way.

        An exit that could not be read leaves the detail empty, and is not
        read as a failure: a runtime that could not be asked says nothing
        about the container.
        """
        failures = 0
        while True:
            # ⚠️ The exit of an earlier run -- a retry, or a sandbox rebuilt
            # with exit:0 on the record -- is only cleared by seeing this one
            # run, and a run over between two looks would be judged by it.
            member.status_detail = None
            member.exit_code = None
            self._create_container(context, capsule, member,
                                   volumes_of(member))
            # As kubelet reports it. It is also how anyone above can tell a
            # capsule that is initializing, for as long as that takes, from
            # one that is stuck, and when the first container started.
            member.status = consts.RUNNING
            self._record_start(member)
            member.save(context)
            self._wait_for_init_container(context, capsule, member, sidecars)
            member.save(context)
            detail = member.status_detail or ''
            if not detail.startswith('exit:') or detail == 'exit:0':
                return
            words = {'name': member.name, 'detail': detail}
            # ⚠️ kubezun finds the exit code in this sentence: keep "Init
            # container <name> failed with exit:<code>".
            if not self._capsule_restarts(capsule):
                raise exception.InitContainerFailed(**words)
            failures += 1
            self._wait_to_retry(
                context, capsule, sidecars, _init_backoff(failures),
                _("Init container %(name)s failed with %(detail)s") % words,
                member)
            self._discard_for_retry(member)

    def _start_sidecar(self, context, capsule, member, volumes_of, sidecars):
        """Start a native sidecar, returning once it counts as started.

        Started means its startup probe passed, or with no probe that it was
        started. Whatever the capsule's restartPolicy, a sidecar that fails
        here is run again rather than failing the capsule, as kubelet does.
        """
        healthcheck = dict(member.healthcheck or {})
        # A rebuild starts it over; only the tallies carry across.
        healthcheck['k8s_probe_state'] = dict(
            _probe_history(healthcheck.get('k8s_probe_state')),
            restarts=_restart_count(member))
        member.healthcheck = healthcheck
        failures = 0
        while True:
            self._create_container(context, capsule, member,
                                   volumes_of(member))
            member.status = consts.RUNNING
            member.status_detail = None
            self._record_start(member)
            member.save(context)
            if self._sidecar_started(context, capsule, member, sidecars):
                return
            failures += 1
            self._wait_to_retry(
                context, capsule, sidecars, _init_backoff(failures),
                _("Sidecar container %s did not start") % member.name,
                member)
            self._discard_for_retry(member, self._gave_up_probe(member))

    def _sidecar_started(self, context, capsule, member, sidecars):
        """Run a sidecar's startup probe until it passes or gives up.

        Not check_probes: that serves running capsules on its own clock, and
        restarts under the capsule's lock, which this create already holds.
        """
        probe = ((member.healthcheck or {}).get('k8s_probes') or
                 {}).get('startupProbe')
        if not probe:
            return True
        state = dict(member.healthcheck.get('k8s_probe_state') or {})
        while True:
            self._stop_if_abandoned(capsule)
            if self._show_container(context, member).status != consts.RUNNING:
                return False
            now = time.time()
            if self._probe_due(state, 'startup', probe, member, now):
                self._schedule_next(state, 'startup', probe, now)
                if self._probe_passed(member, probe, state, 'startup'):
                    state['startup_passed'] = True
                    self._save_probe_state(context, member, state)
                    return True
                self._save_probe_state(context, member, state)
                if self._probe_failed_enough(probe, state, 'startup'):
                    return False
            self._tend_sidecars(context, capsule, sidecars)
            time.sleep(CONF.probe_check_interval)

    def _wait_to_retry(self, context, capsule, sidecars, delay, why,
                       member):
        """Say why the capsule is still Creating, and wait out the back-off.

        And of which container: the capsule has not failed, but what it
        says is about that one. In short steps, so a delete does not have
        to wait for it.
        """
        capsule.failed_container = _name_given(member)
        capsule.status_reason = (_("%(why)s; trying again in %(delay)d "
                                   "seconds") % {'why': why, 'delay': delay})
        capsule.save(context)
        LOG.info("Capsule %(uuid)s: %(reason)s",
                 {'uuid': capsule.uuid, 'reason': capsule.status_reason})
        while delay > 0:
            self._stop_if_abandoned(capsule)
            self._tend_sidecars(context, capsule, sidecars)
            step = min(delay, INIT_CONTAINER_POLL_MAX)
            time.sleep(step)
            delay -= step
        self._stop_if_abandoned(capsule)

    @staticmethod
    def _gave_up_probe(member):
        """'startup' when a sidecar's startup probe is why it is retried.

        _sidecar_started saves the probe state before it gives up, so what
        it saved says whether the probe reached its threshold or the
        sidecar exited on its own.
        """
        healthcheck = member.healthcheck or {}
        probe = (healthcheck.get('k8s_probes') or {}).get('startupProbe')
        state = healthcheck.get('k8s_probe_state') or {}
        if probe and not state.get('startup_passed'):
            threshold = int(probe.get('failureThreshold') or 3)
            if state.get('startup_failures', 0) >= threshold:
                return 'startup'
        return None

    def _discard_for_retry(self, member, probe_kind=None):
        """Clear the way for a member's next attempt.

        A CRI container runs once. The next one is told the next attempt
        number, the same tally a restart keeps, so a pod reports it too.
        probe_kind names the probe that caused this, when one did.
        """
        healthcheck = dict(member.healthcheck or {})
        state = dict(_probe_history(healthcheck.get('k8s_probe_state')),
                     restarts=_restart_count(member) + 1)
        if probe_kind:
            state['last_restart_probe'] = probe_kind
        healthcheck['k8s_probe_state'] = state
        member.healthcheck = healthcheck
        try:
            self.runtime_stub.StopContainer(
                api_pb2.StopContainerRequest(
                    container_id=member.container_id, timeout=10))
            self._remove_container(member.container_id)
        except grpc.RpcError as e:
            # Its next attempt has a name of its own, so this costs disk only.
            LOG.warning("Could not remove container %(id)s before trying "
                        "again: %(err)s",
                        {'id': member.container_id, 'err': e})

    def _tend_sidecars(self, context, capsule, sidecars):
        """Restart a sidecar that exited while the capsule is starting.

        The sweep restarts them once the capsule runs, but skips a capsule
        in Creating, and the init container a sidecar serves is what needs it
        now. The time of the last restart is kept with the tally for back-off.
        """
        for member in sidecars:
            try:
                self._show_container(context, member)
                if member.status == consts.RUNNING:
                    continue
                state = (member.healthcheck or {}).get('k8s_probe_state') or {}
                restarts = _restart_count(member)
                last = state.get('last_restart')
                if last and (time.time() - last < _init_backoff(restarts)):
                    continue
                LOG.info("Sidecar container %(id)s exited (%(detail)s) while "
                         "capsule %(uuid)s starts; restarting it",
                         {'id': member.uuid, 'detail': member.status_detail,
                          'uuid': capsule.uuid})
                if not self._restart_container(context, capsule, member):
                    continue
                healthcheck = dict(member.healthcheck or {})
                healthcheck['k8s_probe_state'] = dict(
                    _probe_history(healthcheck.get('k8s_probe_state')),
                    restarts=_restart_count(member),
                    last_restart=time.time())
                member.healthcheck = healthcheck
                member.status = consts.RUNNING
                member.status_detail = None
                self._record_start(member)
                member.save(context)
            except Exception as e:
                # Its own look at it next round; the init container this is
                # waiting on is what decides the capsule.
                LOG.warning("Could not look after sidecar container %(id)s: "
                            "%(err)s", {'id': member.uuid, 'err': e})

    def _capsule_restarts(self, capsule):
        policy = capsule.restart_policy or {}
        return policy.get('Name') in self.RESTARTING_POLICIES

    def _wait_for_init_container(self, context, capsule, container,
                                 sidecars=()):
        """Wait for an init container to stop, however long that takes.

        A pod puts no limit on this either. The wait holds no thread of the
        operation pool, and a delete interrupts it.
        """
        # Capped: uncapped, the doubling had an init container that ran for
        # two minutes noticed at 255 seconds, and a delete would be noticed
        # no sooner.
        delay = 1
        while True:
            self._stop_if_abandoned(capsule)
            try:
                status = self._show_container(context, container).status
            except grpc.RpcError as e:
                # containerd restarting: the container is still there, and
                # failing the capsule for it would throw its work away.
                LOG.warning("Could not read init container %(id)s: %(err)s",
                            {'id': container.container_id, 'err': e})
                status = consts.RUNNING
            if status == consts.STOPPED:
                return
            if status != consts.RUNNING:
                raise exception.ZunException(
                    _("Container has unexpected status: %s") % status)
            self._tend_sidecars(context, capsule, sidecars)
            time.sleep(delay)
            delay = min(delay * 2, INIT_CONTAINER_POLL_MAX)

    def _show_container(self, context, container):
        container_id = container.container_id
        if not container_id:
            return

        response = self.runtime_stub.ListContainers(
            api_pb2.ListContainersRequest(
                filter={'id': container_id}
            )
        )
        if not response.containers:
            raise exception.ZunException(
                "Container %s is not found in runtime" % container_id)

        container_response = response.containers[0]
        self._populate_container(container, container_response)
        return container

    def _populate_container(self, container, response):
        self._populate_container_state(container, response)

    def _populate_container_state(self, container, response):
        state = response.state
        if state == api_pb2.ContainerState.CONTAINER_CREATED:
            if container.status != consts.RESTARTING:
                # Else its next run, made and not yet started: a look in
                # that instant said Created of a container that had run.
                container.status = consts.CREATED
        elif state == api_pb2.ContainerState.CONTAINER_RUNNING:
            # ⚠️ The CRI has no paused state to report, so a frozen container
            # arrives here as running -- which is how a container that has
            # stopped doing anything gets reported as working normally, and how
            # a paused one would silently resist every attempt to resume it.
            # containerd knows; it is asked only where the answer could differ.
            if container.status == consts.PAUSED and self._still_paused(
                    container.container_id):
                return
            container.status = consts.RUNNING
            new_run = False
            detail = container.status_detail or ''
            if detail.startswith('exit:') or detail == self.STOPPED_BY_OWNER:
                # A recorded exit, or the owner's stop, belongs to a previous
                # run of this container (a probe restart makes a new one
                # under the same record); carrying it into a running
                # container would report the old death on the living.
                container.status_detail = None
                new_run = True
            if new_run or not container.started_at:
                # started_at was only ever written at exit (_record_exit), so
                # every RUNNING container reported null -- the value exists
                # solely in the ContainerStatus response, which the listing
                # this sync reads does not carry. One extra RPC, once per run:
                # unset means never asked, a cleared exit marker means the
                # stored time belongs to the previous run.
                self._record_start(container)
        elif state == api_pb2.ContainerState.CONTAINER_EXITED:
            container.status = consts.STOPPED
            self._record_exit(container)
            if self._between_two_runs(container):
                container.status = consts.RESTARTING
        elif state == api_pb2.ContainerState.CONTAINER_UNKNOWN:
            LOG.debug('State is unknown, status: %s', state)
            container.status = consts.UNKNOWN
        else:
            LOG.warning('Receive unexpected state from CRI runtime: %s', state)
            container.status = consts.UNKNOWN
            container.status_reason = "container state unknown"

    def _record_exit(self, container):
        """Record how a container exited, in status_detail as "exit:<code>".

        The listing this sync reads carries only the state, not the code --
        CRI's ListContainers response has no exit_code field -- so a stopped
        container needs one ContainerStatus call to learn it. Without this the
        record says STOPPED and nothing else, and the consumer above (kubezun)
        can only guess from the status name; it guessed 0, which is the code
        callers read as success. A Job whose command failed was judged
        Completed. Recording the code is what lets a failure look like one.

        Recorded once per run: the marker is cleared when the container runs
        again, so a re-exit re-records. A failed status call leaves the detail
        empty rather than wrong -- absent means "was never told", and the
        consumer falls back to its status-name heuristic, which is the honest
        remainder.
        """
        if container.status_detail == self.ENDS_WITH_ITS_NEXT_EXIT:
            # The exit its owner's signal was sent for, come after the
            # kill had stopped waiting for it: a stop of the owner's.
            self._record_exit_code(container)
            container.status_detail = self.STOPPED_BY_OWNER
            return
        if container.status_detail:
            # Already recorded for this run -- an exit code, or the owner's
            # stop, which must not be overwritten by the code the runtime
            # reports for it (SIGKILL's 137 would read as a crash).
            return
        try:
            resp = self.runtime_stub.ContainerStatus(
                api_pb2.ContainerStatusRequest(
                    container_id=container.container_id))
        except grpc.RpcError as e:
            LOG.warning('Could not read the exit status of %(id)s: %(err)s',
                        {'id': container.container_id, 'err': e})
            return
        st = resp.status
        code = st.exit_code
        if st.reason == 'StartError' and isinstance(container,
                                                    objects.Container):
            # containerd has 128 for every start that was refused, which is
            # what kubernetes shows of a capsule's; docker tells them apart.
            refused = refusals.program(st.message)
            code = refused[0] if refused else code
        container.status_detail = 'exit:%d' % code
        # The same code the docker driver records, so that a caller sees the
        # container's exit status regardless of which backend ran it.
        container.exit_code = code
        # The code is 137 for any kill; only the reason tells this one. As
        # for docker, a yes may be of a process the container started.
        container.oom_killed = (st.reason == 'OOMKilled' if st.reason
                                else None)
        self._note_when_it_ended(container, st)
        if st.started_at:
            # Nanoseconds since the epoch; kubezun reports it as the
            # container's startedAt, which was null for every capsule
            # container before this.
            container.started_at = datetime.datetime.utcfromtimestamp(
                st.started_at / 1e9)

    def get_available_resources(self):
        data = super(CriDriver, self).get_available_resources()
        data['runtimes'] = self._available_runtimes()
        data['labels'] = self._share_volume_labels(data['runtimes'])
        return data

    @staticmethod
    def _share_volume_labels(runtimes):
        """Under which runtimes a container of this host can mount a share.

        Told to the scheduler (ShareVolumeFilter): the container's virtual
        machine mounts it, so the runtime has to be one that has one and
        the host has to have a network for it to reach the file server by.
        """
        able = [name for name in runtimes or []
                if storage_network.enabled(name)]
        return {
            share_volume_filter.RUNTIMES: ','.join(able),
            share_volume_filter.DEFAULT: str(
                storage_network.enabled(CONF.container_runtime)).lower(),
        }

    def capsule_runtimes(self):
        """The handlers a capsule can name, or None if CRI did not answer.

        None rather than an empty list: the tracker then leaves the last
        list it recorded in place, where an empty one would turn every
        capsule that names a runtime away from this host until containerd
        answers again.
        """
        return self._runtime_handlers()

    def _available_runtimes(self):
        handlers = self._runtime_handlers()
        return [] if handlers is None else handlers

    def _runtime_handlers(self):
        """The runtime handlers this node actually offers, from the runtime.

        ⚠️ Without this the node reports an empty list, and the scheduler's
        RuntimeFilter fails every host for any capsule that names a runtime
        -- measured: the first capsule to carry one died NoValidHost on a
        cloud whose every node had the handler. The truth is the runtime's
        own config, which CRI Status carries; a zun.conf list would drift
        from it the day an operator edits containerd and not zun.
        """
        try:
            resp = self.runtime_stub.Status(api_pb2.StatusRequest())
        except grpc.RpcError as e:
            LOG.warning('Could not list runtime handlers: %s', e)
            return None
        names = sorted({h.name for h in resp.runtime_handlers if h.name})
        if names:
            return names
        # An older runtime that predates handler reporting: fall back to the
        # one runtime this host is configured to use, which is the only one
        # anything could ask it for anyway.
        return [CONF.container_runtime] if CONF.container_runtime else []

    # What a container can ask for that the runtime interface has no field
    # for -- LinuxContainerResources carries cpu, memory and swap and
    # nothing else, and containerd never sets the OCI Pids block from the
    # CRI -- is carried by a plugin (see nri), and is unenforceable where
    # that is not running. The `unified` map, which containerd does copy
    # into the OCI spec, is no way round it: the kata agent's cgroup
    # manager does not read it.

    #: The block IO limits, which the CRI cannot carry either but which are
    #: applied on the host instead -- see hostio. Reported as unenforceable
    #: only where the host cannot do it, so a node without the io controller
    #: turns them down rather than accepting them and doing nothing.
    HOST_IO_LIMITS = (
        ('blkio_weight', '--blkio-weight'),
        ('device_read_bps', '--device-read-bps'),
        ('device_write_bps', '--device-write-bps'),
        ('device_read_iops', '--device-read-iops'),
        ('device_write_iops', '--device-write-iops'),
    )

    def unenforceable_limits(self, container):
        """Which of the limits asked for this driver would have dropped."""
        asked = nri.missing(container, _runtime_of(container))
        if not self._can_limit_host_io():
            asked += [(field, option) for field, option in self.HOST_IO_LIMITS
                      if getattr(container, field, None)]
        return asked

    @_found_out_once
    def _can_limit_host_io(self):
        """Whether this node can hold a sandbox to a block IO limit.

        Two things have to be true and neither can be assumed: the host has
        to offer the io controller, and the disk behind the runtime's root
        has to be resolvable, because a throttle rule names a device.
        """
        cached = getattr(self, '_host_io_ok', None)
        if cached is None:
            cached = bool(hostio.has_io_controller() and self._io_device())
            self._host_io_ok = cached
        return cached

    @_found_out_once
    def _io_device(self):
        """The whole disk behind the runtime's root, as MAJ:MIN.

        ⚠️ The disk, never a partition: the io controller matches bios at
        the disk level and a partition's dev_t silently matches nothing.
        """
        cached = getattr(self, '_io_dev', None)
        if cached is not None:
            return cached or None
        self._io_dev = ''
        try:
            src, _err = utils.execute(
                'findmnt', '-no', 'SOURCE', '--target', CONF.cri_root_dir)
            src = src.strip().split('[')[0]
            parent, _err = utils.execute('lsblk', '-no', 'pkname', src)
            parent = [x.strip() for x in parent.strip().splitlines()]
            disk = ('/dev/' + parent[0]) if parent and parent[0] else src
            majmin, _err = utils.execute('lsblk', '-dno', 'MAJ:MIN', disk)
            self._io_dev = majmin.strip().splitlines()[0].strip()
        except Exception as e:
            LOG.warning('Cannot resolve the disk behind %(root)s, so this '
                        'node cannot apply a block IO limit: %(err)s',
                        {'root': CONF.cri_root_dir, 'err': e})
        return self._io_dev or None

    def node_support_disk_quota(self, container=None):
        """Whether this node can hold a container to the disk it asked for.

        Asked for the runtime of the container, or without one for the
        runtime the node uses by default.

        True only when the snapshotter behind that runtime's handler
        implements MAX_SIZE_LABEL. Anything else -- overlayfs, devmapper, a
        handler falling through to containerd's default -- reads as no quota,
        which makes the compute manager refuse a container that asks for one.
        Refusing is the point: a `disk` that is accepted and then not applied
        is worse than one that is turned down, because nothing says so.
        """
        return self._runtime_snapshotter(
            _runtime_of(container)) in QUOTA_SNAPSHOTTERS

    def _runtime_snapshotter(self, runtime=None):
        """The snapshotter containerd prepares a runtime's rootfs with.

        The snapshotter is set per runtime handler, not per node -- containerd
        ships `kata-fc` on devmapper beside handlers left on overlayfs -- so
        the question only has an answer once you name the handler: that of
        the container, or the one zun is configured to ask for.

        CRI Status carries the runtime's own config, which is where this is
        written down; reading it there rather than from zun.conf is the same
        choice _available_runtimes() makes, for the same reason. A handler with
        no snapshotter of its own falls through to a default that Status does
        not report, and that reads as unknown, which is treated as no quota.

        Read once: it cannot change without restarting containerd, and this is
        asked on every container create.
        """
        runtime = runtime or CONF.container_runtime
        return self._runtime_snapshotters().get(runtime) or ''

    @_found_out_once
    def _runtime_snapshotters(self):
        """The snapshotter of every runtime handler, by its name."""
        known = getattr(self, '_snapshotters', None)
        if known is not None:
            return known
        self._snapshotters = {}
        try:
            resp = self.runtime_stub.Status(
                api_pb2.StatusRequest(verbose=True))
        except grpc.RpcError as e:
            LOG.warning('Could not read the runtime config, so this node '
                        'reports no disk quota support: %s', e)
            return self._snapshotters
        try:
            config = json.loads(resp.info.get('config', '{}'))
            self._snapshotters = {
                name: runtime.get('snapshotter') or ''
                for name, runtime in config['containerd']['runtimes'].items()}
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            LOG.warning('Could not find the snapshotters of the runtimes, so '
                        'this node reports no disk quota support: %s', e)
            return self._snapshotters
        LOG.info('Snapshotters of the runtimes: %(all)s. Per-container disk '
                 'quota is supported with %(quota)s.',
                 {'all': ', '.join('%s=%s' % (name, value or '(default)')
                                   for name, value
                                   in sorted(self._snapshotters.items())),
                  'quota': ', '.join(sorted(QUOTA_SNAPSHOTTERS))})
        return self._snapshotters

    def _snapshotter_name(self, runtime=None):
        """The snapshotter to address containerd's snapshot service with.

        The runtime's own answer by default: a second copy of the setting in
        zun.conf drifts the day an operator edits containerd and not zun, and
        the failure is silent -- the snapshot lookup finds nothing and a
        restart quietly rebuilds the container from its image. An explicit
        cri_snapshotter still wins, for a node whose runtime cannot be asked.
        """
        if CONF.cri_snapshotter:
            return CONF.cri_snapshotter
        return self._runtime_snapshotter(runtime) or 'overlayfs'

    def _snapshot_annotations(self, container, disk_size=None,
                              capsule=None):
        """The snapshot labels containerd should prepare this rootfs with.

        `disk` is in GiB and the label is in bytes. A container that asked for
        nothing gets no label, and so gets whatever default the snapshotter is
        configured with -- an explicit 0 would read as "no limit" instead.

        disk_size: the bytes it may write, where that is settled already.
        capsule: the one it is a member of, whose runtime it runs under.
        """
        if not getattr(container, 'disk', None):
            return {}
        if not self.node_support_disk_quota(capsule or container):
            # Reached only if something set `disk` past the compute manager's
            # check. Emitting a label the snapshotter ignores would be the
            # silent drop this driver is trying not to do.
            LOG.warning('Container %(uuid)s asks for %(disk)dG of disk on a '
                        'node whose snapshotter cannot enforce it; no quota '
                        'will be applied.',
                        {'uuid': container.uuid, 'disk': container.disk})
            return {}
        if disk_size is not None:
            return {MAX_SIZE_LABEL: str(disk_size)}
        # Less its image, where the disk holds that too.
        return {MAX_SIZE_LABEL: str(image_guard.writable(
            container, image_guard.packed(container)))}

    def _record_start(self, container):
        """Read when this run of the container started, from the runtime.

        Failure leaves the field as it was: for a first run that is null
        ("was never told"), for a restart it is the previous run's time --
        stale but real, and the next sync retries via the same conditions.
        """
        try:
            resp = self.runtime_stub.ContainerStatus(
                api_pb2.ContainerStatusRequest(
                    container_id=container.container_id))
        except grpc.RpcError as e:
            LOG.warning('Could not read the start time of %(id)s: %(err)s',
                        {'id': container.container_id, 'err': e})
            return
        if resp.status.started_at:
            container.started_at = datetime.datetime.utcfromtimestamp(
                resp.status.started_at / 1e9)

    def _still_paused(self, container_id):
        status = self._task_status(container_id)
        if status is None:
            # Unreadable, so unchanged: reporting it running on the strength of
            # a failed query would resume it in the record and nowhere else.
            return True
        return status in (tasks_pb2.Process.PAUSED,
                          tasks_pb2.Process.PAUSING)

    @staticmethod
    def _as_argv(command):
        """Take the command however the caller wrote it.

        The capsule API splits the string before it gets here and the docker
        driver accepted one, so nothing upstream ever had to. The CRI takes a
        list, and handing a string to a repeated field is accepted silently
        one character at a time: `id` becomes ['i', 'd'], and the runtime
        reports that the file `i` was not found.
        """
        if isinstance(command, str):
            return shlex.split(command)
        return list(command or [])

    def _exec_in_container(self, container_id, cmd, timeout):
        """Run a command inside a container and return its exit code.

        This is the only way to observe a capsule from the outside. Nothing on
        the compute host can reach a capsule's address -- it lives on the
        tenant's OVN network, and a kata sandbox's namespace holds only a tap
        device -- so a probe has to run where the application is.
        """
        # Two clocks. The request's timeout is the runtime's: it kills the
        # command when that runs out. The call's deadline is ours, and it is
        # the only thing that ends the call when the command exits but a
        # child it started keeps its output open -- the runtime waits for
        # that pipe to close, for as long as it takes (a year, for
        # `sleep 365d &`), and no timeout on the request touches that wait.
        # The margin is for the runtime's own drain wait (see
        # drain_exec_sync_io_timeout in the deployed containerd config),
        # so a runtime that does give up answers first, with a reason.
        started = time.monotonic()
        try:
            response = self.runtime_stub.ExecSync(
                api_pb2.ExecSyncRequest(
                    container_id=container_id,
                    cmd=self._as_argv(cmd),
                    timeout=timeout,
                ),
                timeout=timeout + EXEC_REPLY_MARGIN,
            )
        except grpc.RpcError as e:
            if (e.code() == grpc.StatusCode.DEADLINE_EXCEEDED
                    and time.monotonic() - started
                    >= timeout + EXEC_REPLY_MARGIN - 1):
                # Our deadline, not the runtime's: the runtime had its
                # timeout and a margin on top to kill the command and say
                # so, and said nothing. That is what held output looks
                # like on kata, whose shim reports an exec's exit only
                # once its streams close -- so no drain setting reaches
                # it -- and what a hung runtime looks like too. Both are
                # worth the same words to the caller.
                raise exception.Invalid(_(
                    'Command did not finish within %d seconds, or it '
                    'finished but a process it started is still holding '
                    'its output open. Start background processes with '
                    'their output redirected, e.g. '
                    '"cmd >/dev/null 2>&1 &"') % timeout)
            raise
        return response.exit_code, response.stdout, response.stderr

    def _exec_as_docker(self, container_id, cmd, timeout):
        """_exec_in_container, where a program that is not there is a 127.

        And one that may not be run a 126.

        The runtime makes that an error of its own, indistinguishable by
        code from a node in trouble, and it became a 500.
        """
        try:
            return self._exec_in_container(container_id, cmd, timeout)
        except grpc.RpcError as e:
            refused = refusals.program(e.details())
            if not refused:
                raise
            return refused[0], b'', refused[1].encode()

    def execute_create(self, context, container, command, interactive=False):
        """Prepare an exec. The CRI has no separate create step.

        The runtime's synchronous exec takes the command and the container in
        one call, so there is nothing to create and nothing to keep; the
        container id is handed back as the handle execute_run expects.
        """
        if interactive:
            return self._create_streaming_exec(container, command)
        return container.container_id

    def _streaming_exec_url(self, container, command, stdin=True, tty=True):
        """A URL on the runtime's streaming server for one exec.

        Split out of the interactive path because `docker cp` needs the
        same thing for a different reason: a tar has to go in on stdin,
        and the synchronous exec has none.
        """
        try:
            response = self.runtime_stub.Exec(api_pb2.ExecRequest(
                container_id=container.container_id,
                cmd=self._as_argv(command),
                tty=tty,
                stdin=stdin,
                stdout=True,
                # A tty merges stderr into stdout; asking for both is
                # refused by the runtime.
                stderr=not tty,
            ))
        except grpc.RpcError as e:
            if _not_running(e):
                raise _exec_conflict(container.uuid)
            raise
        if not response.url:
            raise exception.ZunException(_(
                'the runtime returned no streaming url for an exec'))
        return response.url

    def _create_streaming_exec(self, container, command):
        """Ask the runtime for a URL an interactive session can attach to.

        Exec, not ExecSync. ExecSync runs the command to completion and hands
        back everything at once, which is the right shape for a probe and the
        wrong one for a terminal: there is nothing to type into. Exec returns a
        URL served by the runtime's own streaming server, which already speaks
        the protocol kubectl expects -- five channels over one websocket,
        stdin, stdout, stderr, error and resize.

        Resize needs no call of its own here. The CRI has no resize RPC: a
        terminal's new size travels on the stream's fifth channel and the
        runtime applies it. Anything that proxies the stream byte for byte
        carries it for free.

        The URL is where the runtime put it -- loopback on this node, a random
        port -- so it is only useful to something running here. That is the
        whole reason the proxy exists.
        """
        return self._streaming_exec_url(container, command,
                                        stdin=True, tty=True)

    def execute_create_stream(self, context, container, command, stdin,
                              **session):
        """A URL on the runtime's streaming server, for zun-wsproxy.

        Made with no terminal, so stdout and stderr come apart, and run
        when the proxy connects to it, not before. The runtime names no exec
        id; the URL is single use and is the exec.
        """
        if session.get('user'):
            # Nothing in every image changes the user, and a command run
            # as somebody else than was asked is worse than one refused.
            raise exception.Invalid(_(
                'a streamed command in this container cannot be given '
                'user'))
        tty = bool(session.get('tty'))
        command = self._in_its_setting(command, session.get('environment'),
                                       session.get('workdir'))
        url = self._streaming_exec_url(container, command, stdin=stdin,
                                       tty=tty)
        # Who asks for a capsule's reads the end as kubernetes puts it.
        words = ({'docker_words': True}
                 if isinstance(container, objects.Container) else {})
        if not tty:
            return dict(words, kind='cri', url=url, exec_id=None)
        # The runtime names no exec; one is named here for the size of
        # its terminal to be left under: see execute_resize.
        # Shaped as docker's are: the API takes no other.
        exec_id = (uuidutils.generate_uuid(dashed=False)
                   + uuidutils.generate_uuid(dashed=False))
        return dict(words, kind='cri', url=url, exec_id=exec_id,
                    size_key=exec_id, tty=True,
                    # Where the proxy reads the size through
                    # zun-stream-gate.
                    permit=gate_permit.seal(
                        {'may': ['size'], 'size_key': exec_id}))

    #: What a command given an environment or a directory is run by. The
    #: runtime's exec takes a command and nothing else, so a shell sets
    #: the two and becomes the command; an image without one cannot be
    #: asked for them, and the runtime says the shell is not there.
    _SHELL = '/bin/sh'

    def _in_its_setting(self, command, environment, workdir):
        """The command, or a shell that sets its environment and directory.

        The words of the command are handed to the shell as arguments and
        never as text, so nothing in them is read as shell.
        """
        argv = self._as_argv(command)
        if not environment and not workdir:
            return argv
        script = ''.join('export %s=%s; ' % (name, shlex.quote(str(value)))
                         for name, value in sorted(environment.items())
                         ) if environment else ''
        if workdir:
            script += 'cd %s && ' % shlex.quote(workdir)
        return [self._SHELL, '-c', script + 'exec "$@"', 'sh'] + argv

    #: Seconds a command left running is given to be started.
    _DETACH_TIMEOUT = 10

    def execute_left_running(self, context, container, command):
        """docker's `exec -d`: start the command and do not wait for it.

        The runtime runs an exec to its end and waits for its output to be
        closed, so a shell starts the command with no output and no input
        of the exec's, and is the one that ends.
        """
        argv = [self._SHELL, '-c',
                '"$@" </dev/null >/dev/null 2>&1 &', 'sh'
                ] + self._as_argv(command)
        code, _out, err = self._exec_in_container(
            container.container_id, argv, self._DETACH_TIMEOUT)
        if code != 0:
            raise exception.Invalid(_(
                'the command could not be started: %s') % (err or code))

    def exec_stream_url(self, exec_id):
        """Where an interactive session made by execute_create is served.

        For this driver the handle IS the url: the runtime hands one back and
        there is nothing else to remember it by.
        """
        return exec_id

    def execute_resize(self, exec_id, height, width):
        """Leave the size for the exec's session to pass on.

        A terminal's size travels on the exec's stream, which a
        zun-wsproxy process on this node holds; docker's clients set it
        with a call of their own, which comes here: see sizes.
        """
        try:
            sizes.tell(sizes.root(CONF.cri_log_root), exec_id,
                       height, width)
        except ValueError as e:
            raise exception.Invalid(_('Cannot size that terminal: %s') % e)

    def execute_detached(self, exec_id):
        """docker's `exec -d`: not something this runtime can do.

        An exec here is run to completion inside one call; there is no
        session to leave behind.
        """
        raise exception.Invalid(_(
            'This host runs an exec to completion and cannot leave one '
            'running; start the command in the background from a shell '
            'instead'))

    def _exited_within(self, container, seconds):
        """Whether the container's process exits within `seconds`."""
        deadline = time.time() + seconds
        while True:
            try:
                resp = self.runtime_stub.ContainerStatus(
                    api_pb2.ContainerStatusRequest(
                        container_id=container.container_id))
                if resp.status.state == api_pb2.CONTAINER_EXITED:
                    return True
            except grpc.RpcError:
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.5)

    def execute_run(self, exec_id, command, timeout=None):
        # Bounded well below the RPC reply timeout. A command that outlives
        # that — `sh` with nothing on stdin is enough — leaves the caller with
        # a server error sixty seconds later instead of being told it ran too
        # long. A timeout the caller asked for (1.57) comes with an RPC
        # deadline of its own.
        timeout = timeout or CONF.cri_exec_timeout
        try:
            exit_code, out, err = self._exec_as_docker(
                exec_id, command, timeout)
        except grpc.RpcError as e:
            if e.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
                raise exception.Invalid(
                    _('Command did not finish within %d seconds') % timeout)
            if e.code() == grpc.StatusCode.RESOURCE_EXHAUSTED:
                # The runtime refuses to send an answer over its own
                # message size (containerd's [grpc] max_send_message_size,
                # 16 MiB by default): the command ran, its output is lost.
                raise exception.Invalid(_(
                    'The command finished, but its output is larger than '
                    'the container runtime will send back; write less, or '
                    'copy large results out as files'))
            if _not_running(e):
                raise _exec_conflict(exec_id)
            if _output_still_held(e):
                # The command is done; what the runtime could not do is
                # collect its output, because a process the command started
                # still holds the write end. The output is gone, and the
                # caller can avoid the next one.
                raise exception.Invalid(_(
                    'The command finished, but a process it started is '
                    'still holding its output open, so the output could not '
                    'be collected. Start background processes with their '
                    'output redirected, e.g. "cmd >/dev/null 2>&1 &"'))
            raise
        # The runtime collects everything before it answers, so the bound
        # is applied to the answer, not while reading. It has a bound of
        # its own: a stream it hands back at exactly that size was cut by
        # it. stdout comes before stderr in the combined output, as before.
        output = exec_output.ExecOutput()
        for stream, data in ((exec_output.STDOUT, out or b''),
                             (exec_output.STDERR, err or b'')):
            output.feed(stream, data)
            if len(data) >= RUNTIME_EXEC_STREAM_MAX:
                output.mark_truncated(stream)
        return output, exit_code

    def _run_probe(self, container, probe, outcome=None):
        """Run one probe. Returns True when it succeeds.

        Only exec probes arrive here: the caller rewrites httpGet, tcpSocket
        and gRPC into an exec against the container itself, because a probe
        cannot reach the container from anywhere else.

        Given a dict as outcome, a failure fills in what kubelet would have
        put in its event: 'output', and 'errored' when the probe could not
        be run at all rather than failed. In kubelet's words throughout --
        stdout then stderr, cut at 10 KiB; a timeout as a failure -- so an
        event built from them cannot be told from kubelet's.
        """
        if outcome is None:
            outcome = {}
        exec_action = (probe or {}).get('exec') or {}
        cmd = exec_action.get('command')
        if not cmd:
            LOG.warning("Probe for container %s has no exec command; "
                        "treating it as failed rather than healthy",
                        container.container_id)
            outcome.update(output='probe has no exec command', errored=True)
            return False

        # The probe's own timeout bounds the tenant's command; the deadline on
        # the exec has to be larger, or the two race. A rewritten network probe
        # already tells its tool to wait timeoutSeconds, so an exec cut off at
        # exactly that leaves no room for the shell to start and reports a
        # failure for a container that answered — intermittently, which is
        # worse than never.
        probe_timeout = int(probe.get('timeoutSeconds') or 1)
        timeout = probe_timeout + CONF.probe_exec_overhead
        try:
            exit_code, out, err = self._exec_in_container(
                container.container_id, list(cmd), timeout)
        except Exception as e:
            # An unreadable probe is a failed probe: reporting healthy here
            # would hide exactly the failure the probe exists to catch.
            LOG.debug("Probe for container %(id)s could not run: %(err)s",
                      {'id': container.container_id, 'err': e})
            timed_out = isinstance(e, exception.Invalid) or (
                isinstance(e, grpc.RpcError) and callable(
                    getattr(e, 'code', None)) and
                e.code() == grpc.StatusCode.DEADLINE_EXCEEDED)
            if timed_out:
                # kubelet counts a timeout as a failure, not an error, and
                # gives the probe's own timeout, not the margin added here.
                outcome.update(
                    output='command timed out: "%s" timed out after %s' % (
                        ' '.join(str(arg) for arg in cmd),
                        _go_duration(probe_timeout)),
                    errored=False)
            else:
                outcome.update(output=_grpc_error_text(e), errored=True)
            return False

        if exit_code != 0:
            LOG.debug("Probe for container %(id)s failed with %(code)s: "
                      "%(err)s",
                      {'id': container.container_id, 'code': exit_code,
                       'err': err[:200] if err else ''})
            data = ((out or b'') + (err or b''))[:PROBE_OUTPUT_MAX]
            outcome.update(output=data.decode('utf-8', 'replace'),
                           errored=False)
        return exit_code == 0

    def owners_held(self):
        response = self.runtime_stub.ListPodSandbox(
            api_pb2.ListPodSandboxRequest())
        owners = [(item.labels or {}).get(self.OWNER_LABEL)
                  for item in response.items]
        return [owner for owner in owners if owner]

    def reap_orphans(self, context, min_age, dry_run=False):
        """Reap sandboxes we labelled that the records do not put here.

        ⚠️ The real authority on this path is Kubernetes, and it is not
        reachable from here -- kubezun holds that answer and sweeps against
        it. What is reachable is the owner label this driver stamps on every
        sandbox it creates, plus the rows that made them. A sandbox carrying
        our label whose row no longer exists is ours to remove, and so is
        one whose row names another host or none: its owner was started
        again elsewhere while this host was away, and what is left here is
        a copy nothing will ever ask after. Anything without the label
        belongs to the kubelet and is never touched.

        Only the rows of the sandboxes found here are read. If they cannot
        be read this raises, and nothing is removed.

        Because the two sweeps can overlap, this one is off unless an
        operator turns it on ([compute] reclaim_orphan_containers = all).
        """
        sandboxes = []
        try:
            response = self.runtime_stub.ListPodSandbox(
                api_pb2.ListPodSandboxRequest())
        except grpc.RpcError as e:
            LOG.debug('Orphan sweep skipped, cannot list sandboxes: %s', e)
            return (0, 0, 0)

        now_ns = time.time() * 1e9
        for item in response.items:
            owner = (item.labels or {}).get(self.OWNER_LABEL)
            if not owner:
                # The kubelet's own. Not ours to judge.
                continue
            age = None
            if item.created_at:
                age = (now_ns - item.created_at) / 1e9
            obj = orphan.RuntimeObject(item.id, age, label=owner)
            obj.owner_uuid = owner
            sandboxes.append(obj)

        here = orphan.held_here(
            context, [obj.owner_uuid for obj in sandboxes], CONF.host)

        def is_claimed(obj):
            return obj.owner_uuid in here

        def remove(obj):
            self.runtime_stub.RemovePodSandbox(
                api_pb2.RemovePodSandboxRequest(pod_sandbox_id=obj.ident))

        return orphan.sweep('k8s.io', sandboxes, is_claimed, remove, min_age,
                            dry_run=dry_run)

    def update_containers_states(self, context, capsules, manager):
        """Refresh capsule state from what the runtime actually reports.

        Without this a capsule keeps the status it had when the last operation
        finished: a container that died is still reported Running, so nothing
        above -- neither Zun nor a virtual-kubelet reading these statuses --
        ever learns the workload is gone.
        """
        for capsule in capsules:
            if capsule.status in (consts.CREATING, consts.REBUILDING,
                                  consts.DELETING, consts.DELETED):
                # Mid-operation; the operation itself owns the status.
                continue
            if self.is_released(capsule):
                # Finished, and its sandbox given back: the runtime has
                # nothing of it to ask after, and nothing will change.
                continue

            # A capsule holds containers; a container created through the
            # Container API is its own only member. Both reach here now that
            # this host serves both and the periodic sweep hands over
            # everything it finds. ⚠️ Assuming capsules did not merely skip
            # containers -- it raised, and one raise ends the whole sweep, so
            # every capsule on the node stopped being reconciled too.
            members = getattr(capsule, 'containers', None)
            aggregate = members is not None
            if not aggregate:
                members = [capsule]
            mains = len(members)
            # Looked after as the others are, but they do not decide the
            # capsule's status: a sidecar between restarts is a running pod.
            sidecars = _sidecars_of(capsule) if aggregate else []

            changed = False
            moved = False
            running = 0
            counted = 0
            for index, container in enumerate(list(members) + sidecars):
                if capsule.status == consts.REBUILDING:
                    # A member's restart found the sandbox dead and handed
                    # the capsule to a rebuild, which owns it from here.
                    break
                old_status = container.status
                old_started = container.started_at
                try:
                    self._show_container(context, container)
                except exception.ZunException:
                    # The runtime does not know this container. That reads as
                    # "gone", but it is also what a container mid-creation and
                    # a runtime still recovering look like, and calling it gone
                    # marks the capsule stopped, terminates the pod and has the
                    # workload rebuilt for nothing. A container that really has
                    # gone is caught by capsule deletion and by the orphan
                    # sweep, both of which check against Kubernetes rather than
                    # against one runtime query.
                    #
                    # ⚠️ One shape must still act: a record already marked dead
                    # whose corpse the runtime no longer holds -- a removed
                    # sandbox takes its containers with it, and a rebuild that
                    # failed half-way leaves exactly this. Skipping it here
                    # skipped the restart machinery too, so the capsule sat
                    # Stopped forever with a policy saying always. A record
                    # not marked dead -- mid-creation, runtime recovering --
                    # carries no exit mark and is left alone as before.
                    LOG.debug("Runtime does not report container %s; leaving "
                              "its status alone", container.container_id)
                    if not ((container.status_detail or '').startswith('exit:')
                            and self._restart_on_exit(context, capsule,
                                                      container)):
                        continue
                except Exception as e:
                    LOG.warning("Could not read state of container %(id)s: "
                                "%(err)s",
                                {'id': container.container_id, 'err': e})
                    continue

                if (container.status in (consts.STOPPED, consts.RESTARTING)
                        and (container.status_detail or '').startswith('exit:')
                        and self._restart_on_exit(context, capsule,
                                                  container)):
                    # Replaced in its own sandbox; the record now describes
                    # the new run, which is what the accounting below sees.
                    pass

                if index < mains:
                    counted += 1
                    if container.status == consts.RUNNING:
                        running += 1
                if container.status != old_status:
                    LOG.info("Container %(id)s changed from %(old)s to "
                             "%(new)s",
                             {'id': container.container_id,
                              'old': old_status, 'new': container.status})
                    if container.save(context, if_unmoved=True) is False:
                        # The probes' round acted on it since this one read
                        # it, and knows better; so for the capsule.
                        moved = True
                        break
                    changed = True
                elif container.started_at != old_started:
                    # Learned without a state change -- a running container
                    # whose start time was read this round. Unsaved it would
                    # be re-read and re-lost every sweep.
                    container.save(context)

            if capsule.status == consts.REBUILDING or moved:
                continue

            if not counted or not aggregate:
                # Nothing to roll up: a lone container already saved itself.
                continue

            if sidecars and self._mains_finished(members):
                self._stop_sidecars(context, sidecars)

            # The capsule is only running while all of its containers are: a
            # capsule reported Running with a dead container inside it is the
            # failure this method exists to surface.
            status = consts.RUNNING if running == counted else consts.STOPPED
            if capsule.status != status:
                LOG.info("Capsule %(uuid)s changed from %(old)s to %(new)s",
                         {'uuid': capsule.uuid, 'old': capsule.status,
                          'new': status})
                capsule.status = status
                if status == consts.RUNNING and capsule.status_reason:
                    # A rebuild that failed after its sandbox was up is
                    # finished here, a container at a time, and not by the
                    # rebuild: what it said last is over all the same. Left,
                    # it would be read as the reason of the next stop.
                    capsule.status_reason = None
                changed = True
            if changed:
                capsule.save(context)

    _mains_finished = staticmethod(ended.mains_finished)

    def trim_logs(self, capsules):
        """Hold what is under cri_log_root to cri_log_budget.

        By removing what capsules that have given back all they held have
        printed, the one that finished longest ago first -- which is the
        one whose files were written to longest ago -- and all of a
        capsule's together. Nothing else is removed: what is left may
        still be more than the budget, and that is said.

        Returns the uuids of the capsules whose logs were removed.
        """
        budget = CONF.cri_log_budget * units.Mi
        if not budget:
            return []
        root = CONF.cri_log_root
        held = logfiles.held(root)
        total = sum(size for size, _written in held.values())
        if total <= budget:
            return []
        finished = []
        for capsule in capsules:
            if not self.is_released(capsule):
                continue
            members = [member.uuid for member in
                       list(getattr(capsule, 'init_containers', None) or []) +
                       list(getattr(capsule, 'containers', None) or [])
                       if member.uuid in held]
            # One that printed nothing has nothing to make room with, and
            # would be answered as one whose logs were removed.
            if sum(held[uuid][0] for uuid in members):
                finished.append((max(held[uuid][1] for uuid in members),
                                 capsule.uuid, members))
        trimmed = []
        for _written, capsule_uuid, members in sorted(finished):
            if total <= budget:
                break
            freed = 0
            for uuid in members:
                try:
                    logfiles.clear(root, uuid)
                except OSError as e:
                    LOG.warning('Could not remove the logs of container '
                                '%(uuid)s of finished capsule %(capsule)s: '
                                '%(err)s', {'uuid': uuid,
                                            'capsule': capsule_uuid,
                                            'err': e})
                    continue
                freed += held[uuid][0]
            total -= freed
            trimmed.append(capsule_uuid)
            LOG.info('Removed the logs of finished capsule %(capsule)s, '
                     '%(freed)d MiB: capsule logs on this node were over '
                     'their %(budget)d MiB',
                     {'capsule': capsule_uuid, 'freed': freed // units.Mi,
                      'budget': CONF.cri_log_budget})
        if total > budget:
            LOG.warning('Capsule logs on this node come to %(total)d MiB, '
                        'over their %(budget)d MiB, and none of it is of a '
                        'capsule that has finished',
                        {'total': total // units.Mi,
                         'budget': CONF.cri_log_budget})
        return trimmed

    @staticmethod
    def is_released(capsule):
        """Whether a finished capsule has given back what it held."""
        return (getattr(capsule, 'status_detail', None) ==
                consts.CAPSULE_RELEASED)

    def finished(self, capsule):
        """Whether nothing of a capsule will run again, by itself or asked."""
        return ended.finished(capsule)

    def release_finished(self, context, capsule):
        """Take down the sandbox of a finished capsule, and its addresses.

        As a kubelet does when a pod ends. The log files are on the host
        and stay, with the record, until the capsule is deleted; a VM, an
        address out of the tenant's subnet and the volumes do not have to
        be kept for a file to be read. Raises what the delete would: the
        caller marks the capsule only when this returned.
        """
        pod_id = capsule.container_id
        if pod_id:
            self._delete_sandbox(context, capsule, pod_id)
            self._delete_neutron_ports(context, capsule)
        self._release_shares(capsule)

    def _stop_sidecars(self, context, sidecars):
        """Stop sidecars in reverse order: what they served has finished.

        A pod with a sidecar still completes, which is the point of native
        sidecars. The owner's mark keeps the sweep from restarting them.
        """
        for member in reversed(sidecars):
            if (member.status != consts.RUNNING or
                    member.status_detail == self.STOPPED_BY_OWNER):
                continue
            LOG.info("Stopping sidecar container %s: the capsule's main "
                     "containers have finished", member.uuid)
            try:
                self.runtime_stub.StopContainer(
                    api_pb2.StopContainerRequest(
                        container_id=member.container_id, timeout=10))
            except grpc.RpcError as e:
                LOG.warning("Could not stop sidecar container %(id)s: %(err)s",
                            {'id': member.uuid, 'err': e})
                continue
            member.status = consts.STOPPED
            member.status_detail = self.STOPPED_BY_OWNER
            member.save(context)

    def check_probes(self, context, capsules):
        """Run any probe that is due.

        Separate from the state sync because the two answer to different
        clocks: state is reconciled on the service's own interval, while a
        probe has the period its author asked for. Riding the state sync meant
        every probe ran at that interval whatever periodSeconds said, so a
        five-second liveness check took a minute to notice anything.
        """
        exited = self._exited_containers() if capsules else set()
        for capsule in capsules:
            # Stopped too: a capsule is as soon as one member is down, which
            # can be for minutes, and the others go on running beside it.
            if capsule.status not in (consts.RUNNING, consts.STOPPED):
                continue
            try:
                self._notice_exits(context, capsule, exited)
                self._end_back_offs(context, capsule)
            except Exception as e:
                LOG.warning("Could not look after the restarts of capsule "
                            "%(uuid)s: %(err)s",
                            {'uuid': capsule.uuid, 'err': e})
            sidecars = _sidecars_of(capsule)
            for container in list(capsule.containers) + sidecars:
                if container.status != consts.RUNNING:
                    continue
                try:
                    self._check_probes(context, capsule, container)
                except Exception as e:
                    # One container's probe must not stop the rest from running.
                    LOG.warning("Probes for container %(id)s failed to run: "
                                "%(err)s",
                                {'id': container.container_id, 'err': e})

    def check_healthchecks(self, context, containers):
        """Run the healthcheck of each container of its own that is due.

        Docker's HEALTHCHECK, which the runtime here does not have: the
        record carried the check and nothing ran it, so `docker inspect`
        had no State.Health and a compose service waiting on
        `condition: service_healthy` waited for good.
        """
        watches = self.__dict__.setdefault('_health_watches', {})
        now = time.monotonic()
        seen = set()
        for container in containers:
            spec = container.healthcheck or {}
            argv = healthcheck.command(spec)
            if argv is None:
                continue
            seen.add(container.uuid)
            if (container.status != consts.RUNNING
                    or not container.container_id):
                # What it last was is what it stays, as with docker.
                continue
            watch = watches.get(container.uuid)
            if watch is None or watch['instance'] != container.container_id:
                # Started, or started again: every start here is a new
                # container to the runtime. One this service merely has
                # not seen yet -- it was restarted itself -- keeps the
                # verdict it has and is checked at once.
                new = watch is not None or not container.health
                watch = watches[container.uuid] = {
                    'instance': container.container_id,
                    'started': now if new else None,
                    'due': now + (healthcheck.interval(spec) if new else 0),
                    'busy': False}
                if new and container.health != healthcheck.STARTING:
                    container.health = healthcheck.STARTING
                    container.failing_streak = 0
                    container.health_log = []
                    container.save(context)
            if watch['busy'] or now < watch['due']:
                continue
            watch['busy'] = True
            watch['due'] = now + healthcheck.interval(spec)
            # Not in line: one check may take its whole timeout, and the
            # others are due meanwhile.
            utils.spawn_n(self._run_healthcheck, context, container.uuid,
                          argv, spec, watch)
        for uuid in set(watches) - seen:
            del watches[uuid]

    def remove_the_ended(self, context, containers, manager):
        """Mark for removal the `--rm` containers that have ended.

        Docker removes an auto-remove container itself when it ends, and
        the docker driver notices it gone. The runtime here removes
        nothing, so the driver is the one to notice: the record had the
        flag and nobody read it, and every `docker run --rm` left an
        exited container, and its name, behind.

        Only marked here, with its last state and exit code read first:
        a caller still waiting on it reads those from the record, which
        the manager deletes, with the runtime's container, at its turn.
        """
        restarting = self.RESTARTING_POLICIES
        wanted = [c for c in containers
                  if c.task_state is None and c.container_id
                  and c.status in (consts.RUNNING, consts.STOPPED,
                                   consts.RESTARTING)
                  and (c.auto_remove
                       or (c.restart_policy or {}).get('Name') in restarting)]
        if not wanted:
            return
        exited = self._exited_containers()
        for container in wanted:
            if container.container_id not in exited:
                continue
            if not container.auto_remove:
                try:
                    self._start_again_soon(context, container)
                except Exception as e:
                    # The state sync still comes by.
                    LOG.warning('Could not restart %(id)s under its '
                                'policy: %(err)s',
                                {'id': container.uuid, 'err': e})
                continue
            with lockutils.lock(container.uuid,
                                lock_file_prefix=consts.NAME_PREFIX):
                try:
                    fresh = objects.Container.get_by_uuid(context,
                                                          container.uuid)
                except exception.ContainerNotFound:
                    continue
                if (fresh.task_state is not None
                        or fresh.container_id != container.container_id
                        or fresh.status not in (consts.RUNNING,
                                                consts.STOPPED,
                                                consts.RESTARTING)):
                    # Started again, or being deleted by its owner.
                    continue
                try:
                    self._show_container(context, fresh)
                except Exception as e:
                    LOG.debug('Could not read the last state of %(id)s: '
                              '%(err)s', {'id': fresh.uuid, 'err': e})
                LOG.info('Container %s was to be removed when it ended, '
                         'and has ended', fresh.uuid)
                fresh.status = consts.DELETED
                fresh.save(context)
            manager.release_volumes_of_removed(context, fresh)

    #: Docker's own: a restart is put off by twice as long each time, up
    #: to a minute, and a container that ran this long starts over.
    _RESTART_WAIT_MAX = 60
    _RESTART_RAN_WELL = 10

    def _start_again_soon(self, context, container):
        """Restart under its policy a container of its own that ended.

        Left to the state sync, `--restart always` took up to a minute to
        bring a container back, and docker does it at once. Not in a
        loop either: one that ends as soon as it starts is put off as
        docker puts it off.
        """
        waits = self.__dict__.setdefault('_restart_waits', {})
        wait = waits.get(container.uuid)
        now = time.monotonic()
        if wait and wait['instance'] != container.container_id:
            # Came back, and ended again: how long did it last?
            ran = now - wait['restarted']
            delay = (0 if ran >= self._RESTART_RAN_WELL + wait['delay']
                     else min(self._RESTART_WAIT_MAX,
                              max(1, wait['delay'] * 2)))
            wait = waits[container.uuid] = {
                'instance': container.container_id, 'delay': delay,
                'due': now + delay, 'restarted': now}
        elif not wait:
            wait = waits[container.uuid] = {
                'instance': container.container_id, 'delay': 0,
                'due': now, 'restarted': now}
        if now < wait['due']:
            return
        fresh = objects.Container.get_by_uuid(context, container.uuid)
        if (fresh.task_state is not None
                or fresh.container_id != container.container_id):
            return
        if fresh.status == consts.RUNNING:
            # Not noticed yet that it ended: read it, as the sync would.
            self._show_container(context, fresh)
            if fresh.status == consts.RUNNING:
                return
            fresh.save(context)
        if not (fresh.status_detail or '').startswith('exit:'):
            # Stopped by its owner, who is the one to start it.
            return
        wait['restarted'] = time.monotonic()
        if self._restart_on_exit(context, fresh, fresh):
            fresh.save(context)
        if len(waits) > 4096:
            waits.clear()

    def _run_healthcheck(self, context, uuid, argv, spec, watch):
        start = _health_time()
        try:
            try:
                code, out, err = self._exec_in_container(
                    watch['instance'], argv, healthcheck.timeout(spec))
                output = (out or b'') + (err or b'')
            except Exception as e:
                # Docker's -1: the check did not finish, or could not be
                # run at all.
                code, output = -1, str(e)
            fresh = objects.Container.get_by_uuid(context, uuid)
            if (fresh.container_id != watch['instance']
                    or fresh.status != consts.RUNNING):
                # Stopped or replaced while the check ran: this result is
                # about a container that is no longer there.
                return
            since = (time.monotonic() - watch['started']
                     if watch['started'] is not None else float('inf'))
            health, streak = healthcheck.verdict(
                spec, fresh.health, fresh.failing_streak, code, since)
            if health != fresh.health:
                LOG.info('Container %(id)s is %(health)s by its '
                         'healthcheck (exit code %(code)s)',
                         {'id': uuid, 'health': health, 'code': code})
            fresh.health = health
            fresh.failing_streak = streak
            fresh.health_log = healthcheck.logged(
                fresh.health_log, start, _health_time(), code, output)
            fresh.save(context)
        except exception.ContainerNotFound:
            pass
        except Exception as e:
            LOG.warning('The healthcheck of container %(id)s could not be '
                        'recorded: %(err)s', {'id': uuid, 'err': e})
        finally:
            watch['busy'] = False

    def _check_probes(self, context, capsule, container):
        """Run a running container's probes and act on the result.

        Returns True when something about the container changed.

        Probe state is kept in the container's healthcheck field alongside the
        probe definitions, so a restart of zun-compute loses only the counters
        -- a probe that is still failing simply fails again.
        """
        probes = (container.healthcheck or {}).get('k8s_probes') or {}
        if not probes:
            return False

        # Copied, not referenced: mutating the dict inside healthcheck would
        # make the save below compare a value against itself, find no change,
        # and never persist anything.
        state = dict((container.healthcheck or {}).get('k8s_probe_state') or {})
        changed = False

        # A startup probe gates the other two: until it passes, a slow-starting
        # application must not be restarted for failing a liveness check it was
        # never given time to satisfy.
        now = time.time()

        startup = probes.get('startupProbe')
        if startup and not state.get('startup_passed'):
            if not self._probe_due(state, 'startup', startup, container, now):
                return False
            self._schedule_next(state, 'startup', startup, now)
            if self._probe_passed(container, startup, state, 'startup'):
                state['startup_passed'] = True
            else:
                if self._probe_failed_enough(startup, state, 'startup'):
                    LOG.info("Startup probe for container %s never passed; "
                             "restarting it", container.container_id)
                    if self._restart_for_probe(context, capsule, container,
                                               'startup'):
                        # Counters cleared so the new container is judged on
                        # its own results; the restart tally is kept by the
                        # restart itself, the failure history by this.
                        state = self._state_after_probe_kill(
                            container, state, 'startup')
                self._save_probe_state(context, container, state)
                return True

        readiness = probes.get('readinessProbe')
        if readiness and self._probe_due(state, 'readiness', readiness,
                                         container, now):
            self._schedule_next(state, 'readiness', readiness, now)
            ready = self._probe_passed(container, readiness, state, 'readiness')
            # Recorded on every pass, not only on a change: the reader treats a
            # missing value as "never answered" and keeps traffic away, so a
            # probe that passes first time and never changes would leave the
            # container permanently unready.
            if state.get('ready') != ready:
                LOG.info("Container %(id)s readiness changed to %(ready)s",
                         {'id': container.container_id, 'ready': ready})
                changed = True
            state['ready'] = ready

        liveness = probes.get('livenessProbe')
        if liveness and self._probe_due(state, 'liveness', liveness,
                                        container, now):
            self._schedule_next(state, 'liveness', liveness, now)
            if self._probe_passed(container, liveness, state, 'liveness'):
                pass
            elif self._probe_failed_enough(liveness, state, 'liveness'):
                LOG.info("Liveness probe for container %s failed; restarting "
                         "it", container.container_id)
                if self._restart_for_probe(context, capsule, container,
                                           'liveness'):
                    # Counters cleared so the new container is judged on its
                    # own results; the restart tally is what tells anyone above
                    # that this keeps happening, the failure history why.
                    state = self._state_after_probe_kill(container, state,
                                                         'liveness')
                changed = True

        self._save_probe_state(context, container, state)
        return changed

    @staticmethod
    def _state_after_probe_kill(container, state, kind):
        state = dict(_probe_history(state),
                     restarts=_restart_count(container))
        if container.status != consts.STOPPED:
            # Restarted, not stopped to wait: the restart names its probe.
            state['last_restart_probe'] = kind
        return state

    def _exited_containers(self):
        """The ids of every container on this node that has ended.

        Asked once a round for the whole node, as kubelet does, rather than
        once for every container.
        """
        try:
            listed = self.runtime_stub.ListContainers(
                api_pb2.ListContainersRequest(filter=api_pb2.ContainerFilter(
                    state=api_pb2.ContainerStateValue(
                        state=api_pb2.CONTAINER_EXITED))))
            return {item.id for item in listed.containers}
        except Exception as e:
            # The state sync still comes by.
            LOG.warning('Could not ask which containers have ended: %s', e)
            return set()

    def _notice_exits(self, context, capsule, exited):
        """Record the members that ended, and restart those that are to be.

        Left to the state sync, an exit was seen up to a minute late and
        acted on a minute after that.
        """
        found = [m for m in self._members_to_restart(capsule)
                 if m.status == consts.RUNNING and m.container_id in exited]
        self._restart_members(
            context, capsule, found,
            lambda m: self._note_exit(context, m) and
            # Asked again: the exit can be the one that finished the pod.
            m in self._members_to_restart(capsule) and
            self._restart_on_exit(context, capsule, m))

    def _end_back_offs(self, context, capsule):
        """Restart the members of a capsule whose wait is over.

        On the probes' clock: the state sync looks once a minute, and the
        first waits are 10, 20 and 40 seconds.
        """
        now = time.time()
        due = [m for m in self._members_to_restart(capsule)
               if m.status == consts.STOPPED and
               (m.status_detail or '').startswith('exit:') and
               0 < (_restart_record(m).get('back_off_until') or 0) <= now]
        self._restart_members(
            context, capsule, due,
            lambda m: self._restart_on_exit(context, capsule, m))

    def _members_to_restart(self, capsule):
        mains = list(capsule.containers or [])
        sidecars = _sidecars_of(capsule)
        if sidecars and self._mains_finished(mains):
            # The sync stops these, and they are not to come back.
            return mains
        return mains + sidecars

    def _restart_members(self, context, capsule, members, restart):
        if not members:
            return
        with lockutils.lock(capsule.uuid,
                            lock_file_prefix=consts.NAME_PREFIX):
            # A delete holds this lock throughout; see _restart_for_probe.
            try:
                fresh = objects.Container.get_container_any_type(
                    context, capsule.uuid)
            except exception.ContainerNotFound:
                return
            if (fresh.task_state is not None or
                    fresh.status not in (consts.RUNNING, consts.STOPPED)):
                return
            restarted = [restart(m) for m in members]
            if (any(restarted) and capsule.status == consts.STOPPED and
                    all(m.status == consts.RUNNING
                        for m in capsule.containers)):
                # Left to the sync, the capsule would read as stopped for up
                # to a minute more.
                capsule.status = consts.RUNNING
                capsule.status_reason = None
                capsule.save(context)

    def _note_exit(self, context, member):
        """Put on record that a member ended. False when it is not so now."""
        with lockutils.lock(member.uuid,
                            lock_file_prefix=consts.NAME_PREFIX):
            try:
                fresh = objects.Container.get_container_any_type(
                    context, member.uuid)
            except exception.ContainerNotFound:
                return False
            if (fresh.task_state is not None or
                    fresh.status != consts.RUNNING or
                    fresh.container_id != member.container_id):
                return False
            member.status_detail = None
            self._record_exit(member)
            if not member.status_detail:
                return False
            member.status = consts.STOPPED
            member.save(context)
        LOG.info("Container %(uuid)s ended (%(detail)s)",
                 {'uuid': member.uuid, 'detail': member.status_detail})
        return True

    @staticmethod
    def _probe_due(state, kind, probe, container, now):
        """Whether this probe should run yet.

        Before its first run the container's own start time plus
        initialDelaySeconds decides, which is what stops a slow-starting
        application from being killed for failing a check it was never given
        time to satisfy.
        """
        due = state.get(kind + '_next')
        if due is not None:
            return now >= due
        delay = int(probe.get('initialDelaySeconds') or 0)
        # ⚠️ created_at is the fallback, and it has to be one. started_at is
        # not always set, and `return delay == 0` for that case was a deadlock:
        # a probe with initialDelaySeconds above zero was never due, so it
        # never ran, so _schedule_next never wrote the _next it would have
        # been judged by afterwards, so it was never due again. The container
        # stayed unready for its whole life with nothing logged, because a
        # probe that does not run cannot fail.
        #
        # It hit exactly the pods we ask tenants to write: docs/tenant-guide
        # tells them to set initialDelaySeconds because a Kata guest is slow
        # to start.
        started = (getattr(container, 'started_at', None) or
                   getattr(container, 'created_at', None))
        if started is None:
            return True
        return now >= started.timestamp() + delay

    @staticmethod
    def _schedule_next(state, kind, probe, now):
        period = int(probe.get('periodSeconds') or 10)
        state[kind + '_next'] = now + max(period, 1)

    def _probe_passed(self, container, probe, state, kind):
        """Run one probe and track its results in state.

        Consecutive results decide; a failure also leaves what kubelet
        would have put in an event for it, which nothing clears (see
        PROBE_HISTORY_SUFFIXES).
        """
        outcome = {}
        ok = self._run_probe(container, probe, outcome)
        fail_key, ok_key = kind + '_failures', kind + '_successes'
        if ok:
            state[fail_key] = 0
            state[ok_key] = state.get(ok_key, 0) + 1
            threshold = int(probe.get('successThreshold') or 1)
            return state[ok_key] >= threshold
        state[ok_key] = 0
        state[fail_key] = state.get(fail_key, 0) + 1
        state[kind + '_failed_total'] = (
            state.get(kind + '_failed_total', 0) + 1)
        state[kind + '_last_output'] = _bounded_output(
            outcome.get('output', ''))
        state[kind + '_last_errored'] = bool(outcome.get('errored'))
        state[kind + '_last_failed_at'] = time.time()
        return False

    def _probe_failed_enough(self, probe, state, kind):
        """Whether a probe has failed the number of times it is allowed to.

        Acting on a single failure would restart a container for one dropped
        connection, which is why Kubernetes has failureThreshold at all.
        """
        threshold = int(probe.get('failureThreshold') or 3)
        return state.get(kind + '_failures', 0) >= threshold

    def _save_probe_state(self, context, container, state):
        healthcheck = dict(container.healthcheck or {})
        if healthcheck.get('k8s_probe_state') == state:
            return
        healthcheck['k8s_probe_state'] = state
        container.healthcheck = healthcheck
        container.save(context)

    #: The restart policies that mean "start it again". `unless-stopped`
    #: differs from `always` only across a daemon restart, which docker
    #: handles and this driver has no equivalent of: a container stopped by
    #: its owner never reaches the check below in either case, so here the
    #: two are the same policy.
    RESTARTING_POLICIES = ('always', 'unless-stopped', 'on-failure')

    #: What status_detail holds after the owner stopped the container. The
    #: runtime reports an owner's stop and a death the same way -- EXITED,
    #: with a code -- so the intent has to be recorded where the stop
    #: happens, or a later look cannot tell the two apart. Cleared when the
    #: container runs again, like an exit marker.
    STOPPED_BY_OWNER = 'stopped'

    #: On a running container its owner has sent a signal that ends a
    #: process to, and that had not ended when the kill stopped waiting:
    #: its next exit is its owner's, as dockerd has it (the monitor is
    #: told to let the next exit be the last when the signal is sent,
    #: however long the process takes to obey).
    ENDS_WITH_ITS_NEXT_EXIT = 'ending'

    #: Why a container with `on-failure` stays down once its retries are
    #: spent. Recorded on the container so inspect can say so; docker itself
    #: leaves no trace, and a container that just stops coming back with no
    #: word is what tickets are made of.
    def brings_back(self, container):
        """Whether a container that ended by itself will be started again.

        What _restart_on_exit decides, without doing it: asked by
        what lets go of a stopped container's volume, which must not while
        a restart is still to come. An exit code not known yet counts as a
        restart to come.
        """
        policy = container.restart_policy or {}
        name = policy.get('Name')
        if name not in self.RESTARTING_POLICIES:
            return False
        if container.status_detail in (self.STOPPED_BY_OWNER,
                                       self.ENDS_WITH_ITS_NEXT_EXIT):
            return False
        if name != 'on-failure':
            return True
        code = container.exit_code
        if code is None:
            return True
        if int(code) == 0:
            return False
        limit = int(policy.get('MaximumRetryCount') or 0)
        return not (limit and _restart_count(container) >= limit)

    def _between_two_runs(self, container):
        """Whether a container that exited is waiting for its next run.

        Docker calls that restarting, and its driver records it. The
        runtime here says exited either way, and so did this driver: an
        owner who looked in the wait before the next run read a
        container that had ended for good.

        Of a container of its own only. A capsule's member is reported
        in kubernetes' terms, which have no such state.
        """
        if getattr(container, 'container_type', None) != consts.TYPE_CONTAINER:
            return False
        if not (container.status_detail or '').startswith('exit:'):
            # Stopped by its owner, or an exit that could not be read:
            # _start_again_soon leaves both down.
            return False
        return self.brings_back(container)

    RETRIES_SPENT_REASON = _(
        'This container exited with a non-zero code %(code)s and its '
        'restart policy has used all %(limit)d of its retries, so it was '
        'not started again.')

    def _restart_on_exit(self, context, capsule, container):
        """Apply the restart policy to a container that stopped on its own.

        The CRI has no restart policy -- Kubernetes keeps it in the kubelet,
        which watches container state and recreates -- so this driver has to
        keep it itself, and it was not: `--restart always` reached the record
        and nothing read it, so a container that died stayed dead while the
        docker driver's equivalent came back.

        "It died" and "it was stopped" look the same to the runtime: EXITED,
        with a code. The difference is recorded where the stop happens --
        stop() marks the record STOPPED_BY_OWNER -- so a stopped container
        that carries an exit code is one that died. That mark, and not the
        order in which things were observed, is what this reads: the exit
        is usually seen first by a show, which writes STOPPED to the record
        before this sweep loads it, so the sweep cannot rely on having
        watched the transition itself.

        ⚠️ The record the sweep holds can still be one stop stale, so the
        decision is taken under the lock the stop path takes, against a
        fresh read: if that shows the owner's mark, an operation in flight,
        or a delete, the owner got there first and the container stays
        down.

        `on-failure` restarts a non-zero exit only, and stops after
        MaximumRetryCount restarts when one is set (0 means no cap). The
        count is the one a probe restart keeps, so both kinds of restart
        share one tally. An exit whose code could not be read is not
        restarted: restarting on an unknown code would loop on a runtime that
        cannot be asked.

        A capsule's member waits between restarts as kubelet has it wait
        (_must_wait); _end_back_offs comes back for it. A container of its own
        is restarted at the sync's cadence, one per sweep, which is the only
        back-off it has. Returns True when the container was replaced.
        """
        policy = container.restart_policy or {}
        name = policy.get('Name')
        if name not in self.RESTARTING_POLICIES:
            return False
        if container.task_state is not None:
            # Mid-operation; the operation owns what happens next.
            return False

        with lockutils.lock(container.uuid,
                            lock_file_prefix=consts.NAME_PREFIX):
            try:
                # ⚠️ Not objects.Container.get_by_uuid: that getter filters on
                # TYPE_CONTAINER, and a capsule member is TYPE_CAPSULE_CONTAINER,
                # so for every capsule member -- the whole kubezun path -- it
                # raised ContainerNotFound and this returned False, silently,
                # every sweep. `--restart always` on a capsule never restarted
                # anything.
                fresh = objects.Container.get_container_any_type(
                    context, container.uuid)
            except exception.ContainerNotFound:
                return False
            if (fresh.task_state is not None
                    or fresh.status_detail in (
                        self.STOPPED_BY_OWNER, self.ENDS_WITH_ITS_NEXT_EXIT)
                    or fresh.status in (consts.DELETING, consts.DELETED,
                                        consts.RUNNING)):
                # The owner got there first -- a stop, a delete, or a start
                # of their own -- or an operation is in flight and owns what
                # happens next.
                return False

            if name == 'on-failure':
                code = container.exit_code
                if code is None or int(code) == 0:
                    return False
                limit = int(policy.get('MaximumRetryCount') or 0)
                if limit and _restart_count(container) >= limit:
                    reason = self.RETRIES_SPENT_REASON % {'code': code,
                                                          'limit': limit}
                    if container.status_reason != reason:
                        # Said once, on the record, rather than into the
                        # log every sweep for as long as it stays down.
                        LOG.info("Container %(id)s exited with %(code)s and "
                                 "has used its %(limit)d restarts; leaving "
                                 "it stopped",
                                 {'id': container.uuid, 'code': code,
                                  'limit': limit})
                        container.status_reason = reason
                        container.save(context)
                    return False

            LOG.info("Container %(id)s exited (%(detail)s) with restart "
                     "policy %(policy)s; restarting it",
                     {'id': container.uuid,
                      'detail': container.status_detail or 'exit code '
                      'unknown', 'policy': name})
            if capsule is container:
                # A container of its own. Its sandbox is found by label,
                # not read off the record -- the one id field holds the
                # container's id, and handing that to CreateContainer as a
                # sandbox fails "sandbox not found". _restart_exited is the
                # rebuild the start path already uses for exactly this
                # shape, and it carries the writable layer across, which is
                # what docker's own restart keeps too.
                try:
                    self._restart_exited(context, container)
                except Exception as e:
                    LOG.error("Could not restart container %(id)s: %(err)s",
                              {'id': container.uuid, 'err': e})
                    return False
                # _restart_exited keeps no tally; on-failure's cap needs one,
                # and it is the same tally a probe restart keeps.
                healthcheck = dict(container.healthcheck or {})
                state = dict(healthcheck.get('k8s_probe_state') or {})
                state['restarts'] = _restart_count(container) + 1
                state.pop('last_restart_probe', None)
                healthcheck['k8s_probe_state'] = state
                container.healthcheck = healthcheck
                # What `docker inspect` shows as RestartCount: the tally
                # was kept and never said, so a container that had come
                # back ten times read as one that never had.
                container.restart_count = state['restarts']
            elif not self._sandbox_alive(capsule.container_id):
                # The sandbox itself died -- the pod ceiling OOM-killed a
                # gVisor sentry whose containers overran it, or a VMM
                # crashed. CreateContainer in a dead sandbox is refused, so
                # restarting the one container would retry into the same
                # refusal every sweep, forever.
                sidecars = _sidecars_of(capsule)
                if container.uuid in [m.uuid for m in sidecars]:
                    # Whether the pod comes back is its main containers' call
                    # under its own policy. A sidecar always says yes, and
                    # would rerun a pod that had finished.
                    return False
                capsule.status = consts.REBUILDING
                capsule.save(context)
                self._rebuild_in_background(context, capsule.uuid)
                return False
            else:
                container.healthcheck = dict(
                    container.healthcheck or {},
                    k8s_restart=_restart_record(fresh))
                if self._must_wait(context, container):
                    return False
                LOG.info("Restarting container %s", container.uuid)
                if not self._restart_container(context, capsule, container):
                    self._wait_after_failure(context, container)
                    return False
            # The replacement is created and started; the record still
            # carries the death it was called with.
            container.status = consts.RUNNING
            container.status_detail = None
            self._record_start(container)
            container.save(context)
            return True

    def _sandbox_alive(self, pod_id):
        """Whether the sandbox can still hold a container.

        NOTREADY and gone read the same here: both refuse CreateContainer,
        and the rebuild is the answer to both.
        """
        if not pod_id:
            return False
        try:
            resp = self.runtime_stub.PodSandboxStatus(
                api_pb2.PodSandboxStatusRequest(pod_sandbox_id=pod_id))
        except grpc.RpcError:
            return False
        return resp.status.state == api_pb2.SANDBOX_READY

    def resume_capsule(self, context, capsule, on_done):
        """Pick up a capsule a zun-compute restart caught starting.

        Its thread died with the service. The sandbox on record is replaced
        and everything run again, the way kubelet treats a sandbox it cannot
        vouch for. Returns False when there is no sandbox to go by.
        """
        if not capsule.container_id:
            self._undo_create(context, capsule)
            return False
        self._rebuild_in_background(context, capsule.uuid, on_done)
        return True

    def _rebuild_in_background(self, context, uuid, on_done=None):
        """Hand a rebuild to a thread of its own.

        ⚠️ Not on the sweep: a rebuild runs the init containers again, so it
        takes as long as they do, and the sweep is every capsule on the node.
        Started from the REBUILDING status it leaves on the record, so a
        zun-compute restart finds it (resume_capsule) and the sweep skips it.
        """
        utils.spawn_worker(self._rebuild_under_lock, context, uuid, on_done)

    def _rebuild_under_lock(self, context, uuid, on_done):
        with lockutils.lock(uuid, lock_file_prefix=consts.NAME_PREFIX):
            try:
                # Its own copy: the sweep is still reading the one it holds.
                capsule = objects.Capsule.get_by_uuid(context, uuid)
            except exception.ContainerNotFound:
                return
            if (capsule.status not in (consts.REBUILDING, consts.CREATING)
                    or self._being_deleted(capsule)):
                return
            try:
                self._rebuild_capsule(context, capsule)
            except exception.CapsuleCreateAbandoned:
                # The delete queued behind this lock takes it from here.
                LOG.info("Rebuild of capsule %s stopped for its delete", uuid)
                return
            except Exception as e:
                reason = reasons.for_tenant(e, reasons.NOT_REBUILT)
                # Written with the reason, and not taken away before: it
                # would go and come back with every attempt, as the reason
                # would.
                capsule.failed_container = reasons.failed_container_of(e)
                if not on_done and capsule.status_reason == reason:
                    # The same failure as last sweep: a share that is gone
                    # stays gone, and its owner already has the reason. An
                    # ERROR every sweep for as long as it lasts says nothing
                    # new.
                    LOG.debug("Could not rebuild capsule %(id)s again: "
                              "%(err)s", {'id': uuid, 'err': e})
                else:
                    LOG.error("Could not rebuild capsule %(id)s: %(err)s",
                              {'id': uuid, 'err': e})
                if on_done:
                    self._undo_create(context, capsule)
                    on_done(capsule, e)
                else:
                    # Still dead, and the sweep tries again from this. Stopped
                    # and not Error: Error is where a capsule ends, and this
                    # one comes back when what is in its way is gone. Its
                    # owner is told what that is, since a share that has
                    # moved, say, is in the way until the owner acts.
                    capsule.status = consts.STOPPED
                    capsule.status_reason = reason
                    capsule.save(context)
                return
            if on_done:
                on_done(capsule, None)

    @staticmethod
    def _being_deleted(capsule):
        return (capsule.status in (consts.DELETING, consts.DELETED)
                or capsule.task_state == consts.CONTAINER_DELETING)

    def _rebuild_capsule(self, context, capsule):
        """Rebuild a capsule whose sandbox itself died, keeping its address.

        A sandbox is supposed to outlive its containers, but it can die
        too: the pod ceiling OOM-kills a gVisor sentry whose containers
        overran it, a VMM crashes. The Neutron port is the part that
        survives -- it belongs to the capsule, not the sandbox, and
        create_or_update_port re-binds it by id -- so the capsule keeps
        the address every client of the pod knows it by, the same
        invariant a container restart keeps.

        Init containers run again, the way kubelet reruns them whenever a
        pod's sandbox is recreated: their work was done *into* the old
        sandbox. Every member's restart tally moves, since every member's
        incarnation died with the sandbox.
        """
        LOG.info("Rebuilding capsule %(id)s: its sandbox died and cannot "
                 "hold containers again", {'id': capsule.uuid})
        # The sweep runs on a projectless admin context, and the network
        # path filters by the context's project: security group resolution
        # searches tenant_id=None, finds nothing, and refuses the rebuild
        # with "security group not found" for groups that exist. Measured on
        # the first sandbox death after the ceiling landed. The rebuild acts
        # for the capsule's owner, so it carries the owner's project.
        context = zun_context.RequestContext(
            user_id=capsule.user_id, project_id=capsule.project_id,
            is_admin=True, overwrite=False)
        if capsule.container_id:
            # None for one moved here from a host that lost power: what it
            # ran as there is that host's to remove, when it is back.
            self._delete_sandbox(context, capsule, capsule.container_id)
        requested_networks = self._networks_on_record(capsule)
        self._create_pod_sandbox(context, capsule, requested_networks)
        capsule.save(context)

        def volumes_of(member):
            return {member.uuid: objects.VolumeMapping.list_by_container(
                context, member.uuid)}

        self._run_init_members(context, capsule, volumes_of)
        for member in list(capsule.containers or []):
            self._stop_if_abandoned(capsule)
            volumes = volumes_of(member)
            healthcheck = dict(member.healthcheck or {})
            healthcheck['k8s_probe_state'] = dict(
                _probe_history(healthcheck.get('k8s_probe_state')),
                restarts=_restart_count(member) + 1)
            member.healthcheck = healthcheck
            with _failing_names(member):
                self._create_container(context, capsule, member, volumes)
            member.status = consts.RUNNING
            member.status_detail = None
            self._record_start(member)
            member.save(context)
        capsule.status = consts.RUNNING
        capsule.task_state = None
        # What an earlier rebuild failed for is over. Not before this: an
        # owner would see the reason go and come back with every attempt.
        capsule.status_reason = None
        capsule.failed_container = None
        if not capsule.started_at:
            capsule.started_at = timeutils.utcnow()
        capsule.save(context)

    def make_moved(self, context, capsule):
        """Make here a capsule taken from a host that lost power.

        As a capsule whose sandbox died is made again: on its ports, which
        are bound to this host by that, with its init containers run again
        and every image pulled that this host does not have. Its volumes
        are attached by the caller before this. Raises what stopped it;
        tried again, whatever an earlier try made here is replaced.
        """
        self._rebuild_capsule(context, capsule)

    def unmake_moved(self, context, capsule):
        """Remove what make_moved made here; its ports are kept.

        They are the capsule's, and go when it is deleted.
        """
        if capsule.container_id:
            self._delete_sandbox(context, capsule, capsule.container_id)
            capsule.container_id = None
            capsule.save(context)
        else:
            self._release_cgroup_of_no_sandbox(capsule)
        self._release_shares(capsule)

    @staticmethod
    def _networks_on_record(capsule):
        """What to ask for to have again the networks a capsule has."""
        requested_networks = []
        for network_id, addrs in (capsule.addresses or {}).items():
            addr = next((a for a in addrs if a.get('port')), None)
            net = {
                'network': network_id,
                # Carried from the address record so a rebuild does not
                # change who owns the port's lifetime: True marks a port the
                # creator brought and Zun must never delete.
                'preserve_on_delete': bool((addr or {}).get(
                    'preserve_on_delete')),
            }
            if addr:
                net['port'] = addr['port']
            requested_networks.append(net)
        if not requested_networks:
            raise exception.ZunException(_(
                'Capsule %s records no network to rebuild onto')
                % capsule.uuid)
        return requested_networks

    #: What a container stopped for its probe was always given.
    TIME_TO_STOP_FOR_PROBE = 10

    def _time_to_stop_for_probe(self, capsule, container, kind):
        """The seconds a container whose probe failed is given to stop.

        What the probe itself names, or else its capsule; neither, what it
        always was. As a delete: LEAST_TIME_TO_STOP at the least, and no
        more than this node allows.
        """
        probes = (container.healthcheck or {}).get('k8s_probes') or {}
        probe = probes.get('%sProbe' % kind) or {}
        grace = probe.get('terminationGracePeriodSeconds')
        if grace is None:
            grace = getattr(capsule, 'grace_period', None)
        if not isinstance(grace, int):
            # None, or a record that holds something else than a number.
            return self.TIME_TO_STOP_FOR_PROBE
        return max(self.LEAST_TIME_TO_STOP,
                   min(grace, CONF.compute.capsule_grace_period_max))

    def _stop_for_probe(self, context, container, kind, restarts,
                        grace=TIME_TO_STOP_FOR_PROBE):
        """Stop a container whose probe failed, and leave it down.

        For the time of its back-off, after which it is restarted as one
        that exited is; or for good, under a policy of never restarting.
        """
        grace = self._before_it_is_stopped(context, container, grace)
        try:
            self.runtime_stub.StopContainer(
                api_pb2.StopContainerRequest(
                    container_id=container.container_id, timeout=grace))
        except grpc.RpcError as e:
            LOG.warning("Could not stop container %(id)s, whose probe "
                        "failed: %(err)s",
                        {'id': container.container_id, 'err': e})
            return False
        record = self._note_termination(container, probe=kind)
        if restarts:
            record['back_off_until'] = record['back_off'] + (
                record['last_termination'].get('finished_at') or time.time())
            _set_restart_record(container, record)
        container.status = consts.STOPPED
        container.status_detail = None
        self._record_exit(container)
        container.save(context)
        return True

    def _restart_for_probe(self, context, capsule, container, kind=None):
        """Restart a container whose probe failed, unless its owner acts.

        Returns True when its run was ended. It is then running anew, or
        stopped: to wait out its back-off, or for good (_stop_for_probe).

        The probe sweep holds what it read at the start of the sweep. By
        the time a probe has failed, the capsule may be being deleted,
        or the container stopped, by a request whose operation runs in a
        thread of its own. Restarting then would create a container in a
        sandbox on its way out. So: under the capsule's lock, which a
        delete holds throughout, and on a fresh read.
        """
        with lockutils.lock(capsule.uuid,
                            lock_file_prefix=consts.NAME_PREFIX):
            try:
                fresh_capsule = objects.Container.get_container_any_type(
                    context, capsule.uuid)
                fresh = objects.Container.get_container_any_type(
                    context, container.uuid)
            except exception.ContainerNotFound:
                return False
            for current, allowed in (
                    # Stopped when another of its members is down.
                    (fresh_capsule, (consts.RUNNING, consts.STOPPED)),
                    (fresh, (consts.RUNNING,))):
                if (current.task_state is not None or
                        current.status not in allowed):
                    LOG.info('Not restarting container %(id)s for its '
                             'probe: %(uuid)s is %(status)s/%(task)s now',
                             {'id': container.container_id,
                              'uuid': current.uuid,
                              'status': current.status,
                              'task': current.task_state})
                    return False
            container.healthcheck = dict(
                container.healthcheck or {},
                k8s_restart=_restart_record(fresh))
            record = _restart_record(container)
            # As kubelet: judged by the end of the run before this one, this
            # one having still been running when it looked.
            before = (record.get('last_termination') or {}).get('finished_at')
            now = time.time()
            restarts = (container.restart_policy or {}).get('Name') != 'no'
            grace = self._time_to_stop_for_probe(capsule, container, kind)
            if not restarts or (before and
                                _in_back_off(record, before, now)):
                return self._stop_for_probe(context, container, kind,
                                            restarts, grace=grace)
            if before:
                _next_back_off(record, before, now)
                _set_restart_record(container, record)
            if not self._restart_container(context, capsule, container,
                                           grace=grace, pre_stop=True):
                return False
            # ⚠️ The sync reads it only after it saw an exit, and it sees none
            # here. initialDelaySeconds is counted from it: left as it was,
            # the new container was probed at once, and one slow to start was
            # killed before it could be ready, every time. The caller saves.
            self._record_start(container)
            return True

    def _restart_container(self, context, capsule, container,
                           grace=TIME_TO_STOP_FOR_PROBE, pre_stop=False):
        """Replace a container in place, keeping its sandbox.

        A CRI container runs once: after it stops, the runtime refuses to start
        it again ("container is in CONTAINER_EXITED state"), so a restart means
        creating a new one. That was the whole gap behind a liveness probe --
        it fired, the start was rejected, and the pod went on reporting healthy
        with a dead application inside it.

        The sandbox is reused rather than recreated, so the capsule keeps its
        address. Losing it would send every client of this pod to look the
        service up again, which a container restart has no business causing.

        Returns True when the container was replaced.
        """
        old_id = container.container_id
        # Recorded before the replacement is created: the runtime is told the
        # attempt number, and it reads it back off the container.
        restarts = _restart_count(container) + 1
        healthcheck = dict(container.healthcheck or {})
        # The new run has passed no probe yet: kept, it was ready, and past
        # its startup probe, for what the run before it had done.
        state = dict(_probe_history(healthcheck.get('k8s_probe_state')),
                     restarts=restarts)
        # A probe restart names its probe once this returns; one that had to
        # wait was stopped for its probe earlier, and that is on record.
        last = _restart_record(container).get('last_termination') or {}
        if last.get('container_id') == old_id and last.get('probe'):
            state['last_restart_probe'] = last['probe']
        healthcheck['k8s_probe_state'] = state
        container.healthcheck = healthcheck

        if pre_stop:
            # Of one that still runs and is stopped for its probe; one that
            # ended by itself has nothing left to do before it is stopped.
            grace = self._before_it_is_stopped(context, container, grace)
        try:
            try:
                self.runtime_stub.StopContainer(
                    api_pb2.StopContainerRequest(
                        container_id=old_id, timeout=grace))
            except grpc.RpcError as e:
                # Already gone or already stopped, which is where a failing
                # liveness probe usually finds it.
                LOG.debug("Container %(id)s did not need stopping: %(err)s",
                          {'id': old_id, 'err': e})
            self._note_termination(container)

            volumes = {container.uuid: objects.VolumeMapping.list_by_container(
                context, container.uuid)}
            self._create_container(context, capsule, container, volumes)

            try:
                self.runtime_stub.RemoveContainer(
                    api_pb2.RemoveContainerRequest(container_id=old_id))
            except grpc.RpcError as e:
                # The replacement is already running; a leftover record costs
                # disk, not correctness.
                LOG.warning("Could not remove replaced container %(id)s: "
                            "%(err)s", {'id': old_id, 'err': e})
            return True
        except Exception as e:
            # Left visible rather than swallowed: a restart that silently fails
            # is the failure the probe existed to catch, now hidden one level
            # deeper.
            LOG.error("Could not restart container %(id)s: %(err)s",
                      {'id': old_id, 'err': e})
            return False

    # ------------------------------------------------------------------
    # ContainerDriver: a container is a sandbox with one container in it.
    #
    # Every helper below this line is the one the capsule path already uses.
    # The container plays both roles -- it owns the sandbox and it is the
    # container -- which works because Capsule and Container are sibling
    # classes over one table and carry the same fields.
    # ------------------------------------------------------------------

    # The label that ties a sandbox back to the container that owns it. The
    # container records the container id, because that is what exec, logs and
    # stats need; the sandbox is found by this label, so a create interrupted
    # between the two leaves something a sweep can still recognise rather than
    # an anonymous sandbox nobody will ever claim.
    OWNER_LABEL = 'io.zun.container.uuid'

    # The runtime pulls each container's image as it is created,
    # for capsules and plain containers alike.
    pulls_own_images = True

    def create(self, context, container, image, requested_networks,
               requested_volumes):
        """Create a container in a sandbox of its own, without starting it.

        Created, not started: the Container API separates the two, and the
        caller starts it afterwards when it was asked to run. The capsule path
        does start what it creates -- a capsule has no half-built state to be
        in -- so this cannot simply reuse it and must undo that one step.
        """
        # Before anything is made: a refusal after the sandbox exists would
        # leave a VM behind under kata.
        _refuse_what_cri_cannot_carry(container)
        _refuse_shm_over_a_volume(container, requested_volumes)
        try:
            self._create_pod_sandbox(
                context, container, requested_networks,
                labels={self.OWNER_LABEL: container.uuid})
            # The sandbox id lands in container_id; _create_container reads
            # it as the sandbox to place into and then overwrites it with the
            # container id it gets back. Both are needed for a moment and
            # only one field holds them, which is why the sandbox is
            # labelled.
            try:
                self._create_container(context, container, container,
                                       requested_volumes, start=False)
            except (grpc.RpcError, imagegroups.NotInTheImage) as e:
                if not _names_what_its_image_has_not(e):
                    raise
                # docker finds this out when the container starts: its
                # create answers 201, the start fails, and the container
                # is there to be looked at and removed. The runtime here
                # looks the user up as the container is made, so the
                # create failed and left nothing, and one client saw
                # either by the node it was given. A stand-in is made
                # that runs as the image says and is never started: the
                # start makes the one that was asked for, and fails as
                # docker's does.
                LOG.info('Container %(uuid)s asks for a user or group its '
                         'image has not (%(why)s); it is created all the '
                         'same and refused when it is started',
                         {'uuid': container.uuid,
                          'why': e.details() if isinstance(e, grpc.RpcError)
                          else e})
                container.container_id = (self._sandbox_of(container) or
                                          container.container_id)
                self._create_container(context, container, container,
                                       requested_volumes, start=False,
                                       without_user=True)
        except Exception:
            # ⚠️ As for a capsule: the manager unsets the host and the API
            # then drops the row without telling this node, so the sandbox
            # and its port are left to nobody. The orphan sweep takes the
            # sandbox, never the port (measured 2026-12-17: an image that
            # was refused left three ports).
            with excutils.save_and_reraise_exception():
                if container.container_id:
                    container.container_id = (self._sandbox_of(container) or
                                              container.container_id)
                self._undo_create(context, container)
        container.status = consts.CREATED
        container.status_reason = None
        return container

    def check_container_exist(self, container):
        """Whether the runtime still has this container.

        Asked before a rebuild, to decide whether there is anything to tear
        down. ⚠️ Answering by exception -- which is what not implementing it
        did -- makes rebuild fail without changing anything, and a rebuild that
        changes nothing looks exactly like one that worked.
        """
        if not container.container_id:
            return False
        try:
            response = self.runtime_stub.ListContainers(
                api_pb2.ListContainersRequest(
                    filter=api_pb2.ContainerFilter(
                        id=container.container_id)))
        except grpc.RpcError as e:
            LOG.debug('Could not look for container %(id)s: %(err)s',
                      {'id': container.container_id, 'err': e})
            return False
        return bool(response.containers)

    def _sandbox_of(self, container):
        """Find the sandbox holding this container.

        By label rather than by a stored id: there is one id field and the
        container id has the stronger claim on it. Falls back to asking the
        runtime which sandbox the container is in, which covers a container
        created before the label existed.
        """
        try:
            response = self.runtime_stub.ListPodSandbox(
                api_pb2.ListPodSandboxRequest(
                    filter=api_pb2.PodSandboxFilter(
                        label_selector={self.OWNER_LABEL: container.uuid})))
            if response.items:
                return response.items[0].id
        except grpc.RpcError as e:
            LOG.debug('Could not list sandboxes by owner label: %s', e)

        if not container.container_id:
            return None
        try:
            response = self.runtime_stub.ListContainers(
                api_pb2.ListContainersRequest(
                    filter=api_pb2.ContainerFilter(id=container.container_id)))
            if response.containers:
                return response.containers[0].pod_sandbox_id
        except grpc.RpcError as e:
            LOG.debug('Could not find the sandbox of %s: %s',
                      container.container_id, e)
        return None

    def delete(self, context, container, force):
        """Remove a container and the sandbox that held it.

        The sandbox goes too: it exists only for this container, and leaving
        it keeps a network namespace, a Neutron port and, under Kata, a virtual
        machine.
        """
        pod_id = self._sandbox_of(container)
        if pod_id:
            self._delete_sandbox(context, container, pod_id)
        elif container.container_id:
            # No sandbox to be found, but the container is recorded: remove
            # what can be removed rather than leaving both.
            self._remove_container(container.container_id)
        self._delete_neutron_ports(context, container)
        logfiles.remove(CONF.cri_log_root, container.uuid)
        hostsfile.remove(CONF.cri_hosts_root, container.uuid)
        sizes.forget(sizes.root(CONF.cri_log_root), container.uuid)

    def start(self, context, container):
        if not container.container_id:
            raise exception.ZunException(_(
                'Container %s was never created on this host') % container.uuid)
        rebuilt = False
        if (self._sandbox_is_behind(container) or
                self._sandbox_was_put_away(container)):
            self._move_to_a_new_sandbox(context, container)
            # Said when what it wrote could not be taken along.
            rebuilt = container.status_reason == self.REBUILT_REASON
        if self._stands_in(container):
            try:
                self._create_again_with_volumes(context, container)
            except Exception as e:
                if _names_what_its_image_has_not(e):
                    # What docker has of a container it could not start.
                    # Left unset it reads as 0, and a start that failed
                    # as a run that ended well.
                    container.exit_code = self.COULD_NOT_START
                raise
        elif self._left_for_the_start(context, container):
            self._create_again_with_volumes(context, container)
        try:
            self.runtime_stub.StartContainer(
                api_pb2.StartContainerRequest(
                    container_id=container.container_id))
        except grpc.RpcError as e:
            if 'CONTAINER_EXITED' not in (e.details() or ''):
                # One made anew for this start (its sandbox was put away
                # when it stopped) and not started. The sync would say
                # how, but leaves one alone that has a code from the run
                # before: it read "exited 0" however often it failed.
                _says_how_it_was_not_run(container, e)
                raise
            # A CRI container is not a docker container. Once it has exited the
            # runtime will not start it again and offers no flag that makes it
            # -- but docker will, and the Container API was written against
            # docker, so "stop then start" is a thing users expect to work.
            # Rebuilding it in the sandbox it died in is what keeps that
            # promise, and keeps the address: the address belongs to the
            # sandbox, not to the container.
            self._restart_exited(context, container)
            rebuilt = True
        container.status = consts.RUNNING
        if not rebuilt:
            # A reason left over from an earlier failure would outlive it.
            # The one _restart_exited just set has to survive, though: it
            # describes the container that is running now.
            container.status_reason = None
        self._count_restarts_again(container)
        # And the wait before its next restart (_start_again_soon), as
        # docker's: the owner who mended what it failed on does not wait
        # out the minute its failures had built up.
        self.__dict__.get('_restart_waits', {}).pop(container.uuid, None)
        self._begins_a_run(container)
        return container

    def _begins_a_run(self, container):
        """Forget how the run before this start ended.

        The owner's stop, or an exit, is marked on the record, and the
        mark was taken off by the next look that found the container
        running. A container that ended within a second of its start was
        never found so: it still read as stopped by its owner, and its
        restart policy let it lie.
        """
        detail = container.status_detail
        if not isinstance(detail, str) or not (
                detail in (self.STOPPED_BY_OWNER,
                           self.ENDS_WITH_ITS_NEXT_EXIT)
                or detail.startswith('exit:')):
            return
        container.status_detail = None
        # What the look that took the mark off did too.
        self._record_start(container)

    @staticmethod
    def _count_restarts_again(container):
        """A start of the owner's: restarts are counted from here.

        As docker's RestartCount goes back to 0 at one. The count is of
        the times the container came back by itself -- its restart
        policy, a probe -- and what an on-failure policy's limit is held
        against, so a container started by hand had no tries left.
        """
        if _restart_count(container):
            healthcheck = dict(container.healthcheck or {})
            state = dict(healthcheck.get('k8s_probe_state') or {})
            state['restarts'] = 0
            state.pop('last_restart_probe', None)
            healthcheck['k8s_probe_state'] = state
            container.healthcheck = healthcheck
        if getattr(container, 'restart_count', None):
            container.restart_count = 0

    #: The sandbox of a stopped container is a machine that goes on
    #: running with the container's volumes plugged in, so it is put away
    #: once the container has stopped (part_from_volumes), before they are
    #: let go, and the start makes another.
    releases_volumes_of_stopped = True
    machine_outlives_container = True

    def part_from_volumes(self, context, container):
        """Stop the sandbox of a stopped container, which unplugs them.

        Stopped and not removed: it holds what the container wrote, which
        the next start carries into the sandbox it makes
        (_move_to_a_new_sandbox). Its ports stay the container's, so the
        addresses do.
        """
        sandbox = self._sandbox_of(container)
        if sandbox is None:
            return
        if not self._stop_sandbox(sandbox):
            return
        LOG.info('Sandbox %(id)s of stopped container %(uuid)s was stopped '
                 'too; the start makes another',
                 {'id': sandbox, 'uuid': container.uuid})

    def _stop_sandbox(self, sandbox):
        """Stop a sandbox for good. False if this service already has.

        Asked twice, the runtime takes down its network twice, and a start
        waits for that. Remembered here and not read from the runtime,
        whose "not ready" is also said of one that died with its network
        still up; forgotten with the service, which stops it once more.
        """
        stopped = self.__dict__.setdefault('_sandboxes_stopped', set())
        if sandbox in stopped:
            return False
        try:
            self.runtime_stub.StopPodSandbox(
                api_pb2.StopPodSandboxRequest(pod_sandbox_id=sandbox))
        except grpc.RpcError as e:
            if e.code() != grpc.StatusCode.NOT_FOUND:
                raise
        stopped.add(sandbox)
        return True

    def _sandbox_was_put_away(self, container):
        """Whether the container has a sandbox that no longer runs.

        One with no sandbox at all is not for the start to make whole.
        """
        sandbox = self._sandbox_of(container)
        return sandbox is not None and not self._sandbox_alive(sandbox)

    #: {image: {group: number}}, of the images lately asked about. An
    #: image is its content, so what was read of one stays true.
    _groups_of_images = collections.OrderedDict()

    def _gids_in_image(self, container, image, names):
        """The numbers an image gives the groups a container named.

        `--group-add audio`. The runtime interface takes numbers alone,
        and docker reads the number off the image's /etc/group; here it
        is read out of the image's layers (imagegroups), in the helper
        process that reads the content store.
        """
        image = self.local_image_id(image) or image
        numbers = self._groups_of_images.get(image)
        if numbers is None:
            request = {'action': 'groups', 'image': image}
            answer = self._run_commit_cli(dict(request))
            if answer.get('missing'):
                # A layer another image had unpacked already was never
                # fetched: see LayersNotHere.
                self._fetch_layers(container, image, answer['missing'])
                answer = self._run_commit_cli(dict(request))
                if answer.get('missing'):
                    raise imagegroups.CannotBeRead(
                        'its layers are not kept on this host')
            if 'unreadable' in answer:
                raise imagegroups.CannotBeRead(answer['unreadable'])
            numbers = answer['groups']
            self._groups_of_images[image] = numbers
            while len(self._groups_of_images) > 64:
                self._groups_of_images.popitem(last=False)
        return imagegroups.gids(numbers, names)

    #: docker's exit code of a container whose start it refused.
    COULD_NOT_START = 128

    def _stands_in(self, container):
        """Whether what was made is a stand-in for what was asked for.

        One made without the user it is to run as (see create()). Making
        the one asked for is refused by the runtime, in its own words,
        and the stand-in is left for the next start to be refused too.
        """
        try:
            status = self.runtime_stub.ContainerStatus(
                api_pb2.ContainerStatusRequest(
                    container_id=container.container_id)).status
        except grpc.RpcError:
            return False
        return (status.state == api_pb2.ContainerState.CONTAINER_CREATED
                and STANDS_IN in status.annotations)

    def _left_for_the_start(self, context, container):
        """Whether a volume attached since the create is not in what was made.

        A mount may ask to be attached at the start (API 1.72). The runtime
        fixes a container's mounts when it is created, so the container was
        made without that one. Only one that has never run is looked at: one
        that exited is made again by the start in any case, with every
        volume it has by then.
        """
        late = [v for v in objects.VolumeMapping.list_by_container(
            context, container.uuid)
            if at_start.asked(v) and v.connection_info]
        if not late:
            return False
        try:
            status = self.runtime_stub.ContainerStatus(
                api_pb2.ContainerStatusRequest(
                    container_id=container.container_id)).status
        except grpc.RpcError:
            return False
        if status.state != api_pb2.ContainerState.CONTAINER_CREATED:
            return False
        mounted = {m.container_path for m in status.mounts}
        return any(v.container_path not in mounted for v in late)

    def _create_again_with_volumes(self, context, container):
        """Replace a container that never ran with one that has its volumes.

        In the same sandbox, so the address is kept. Nothing was written in
        the one replaced: it never ran. Made before the other is removed, for
        the reason given in _restart_exited.
        """
        sandbox = self._sandbox_of(container)
        if sandbox is None:
            raise exception.ZunException(_(
                'The sandbox that held container %s is gone, so it cannot be '
                'started') % container.uuid)
        unstarted = container.container_id
        volmaps = objects.VolumeMapping.list_by_container(context,
                                                          container.uuid)
        attempt = self._attempt_of(unstarted) + 1
        container.container_id = sandbox
        try:
            self._create_container(context, container, container,
                                   {container.uuid: volmaps},
                                   start=False, attempt=attempt,
                                   instead_of=unstarted)
        except Exception:
            with excutils.save_and_reraise_exception():
                container.container_id = unstarted
        self._remove_container(unstarted)
        LOG.info('Container %(uuid)s was made again as %(new)s in place of '
                 '%(old)s, with the volumes attached as it starts',
                 {'uuid': container.uuid, 'new': container.container_id,
                  'old': unstarted})

    #: Said to whoever starts a container the runtime would not restart,
    #: when carrying the writable layer over also failed. Not an error --
    #: the container is running -- but the thing now running is not the
    #: thing that stopped, and nobody would guess that.
    REBUILT_REASON = _(
        'This container had exited, and the runtime does not start an exited '
        'container again. It was rebuilt from its image in the sandbox it '
        'died in, so its address and its volumes are unchanged and anything '
        'written inside the container itself is not.')

    def _restart_exited(self, context, container):
        """Give an exited container a fresh incarnation in its own sandbox.

        Said out loud rather than done quietly: what comes back is a new
        container from the same image, and a caller who wrote something
        into the old one and got a successful start would otherwise have
        no way to learn it is gone.
        """
        sandbox = self._sandbox_of(container)
        if sandbox is None:
            raise exception.ZunException(_(
                'The sandbox that held container %s is gone, so it cannot be '
                'started again') % container.uuid)
        # ⚠️ Build the replacement before removing the corpse. The record holds
        # one container id; show() marks a container Error when the runtime
        # does not know that id, so any instant where it names nothing is an
        # instant where a concurrent status read fails the container for good.
        # Removing first left a window measured in seconds -- long enough that
        # a caller polling every three seconds hit it and a test sleeping
        # fourteen never did. Creating first keeps the recorded id naming
        # something that exists at every instant: the old one until the new one
        # is saved.
        dead = container.container_id
        volmaps = objects.VolumeMapping.list_by_container(context,
                                                          container.uuid)
        # Both incarnations are in the sandbox at once, so the new one needs a
        # name of its own: the runtime names a container by its name and its
        # attempt number, and reusing both would collide with what is still
        # there.
        attempt = self._attempt_of(dead) + 1
        # _create_container reads the sandbox out of this field and then
        # overwrites it with the id of what it made.
        container.container_id = sandbox
        try:
            self._create_container(context, container, container,
                                   {container.uuid: volmaps} if volmaps else {},
                                   start=False, attempt=attempt,
                                   instead_of=dead)
        except Exception:
            with excutils.save_and_reraise_exception():
                # The record still points at the dead container, which is a
                # truer thing to say than the sandbox id it was holding.
                container.container_id = dead
        # Between create and start the new incarnation's writable layer is
        # an empty directory and the dead one's still exists: the only
        # moment the layer can be carried across. docker's stop/start keeps
        # this layer, and the Container API was written against docker.
        carried = self._carry_writable_layer(dead, container.container_id)
        try:
            self.runtime_stub.StartContainer(
                api_pb2.StartContainerRequest(
                    container_id=container.container_id))
        except Exception as e:
            with excutils.save_and_reraise_exception():
                unstarted = container.container_id
                container.container_id = dead
                # What docker has of a container whose command it could
                # not run. Left as it was it read as the 0 of the run
                # before, and a start that failed as a run that ended well.
                _says_how_it_was_not_run(container, e)
                # Not left in the sandbox: it holds the name and the
                # attempt the next start asks for, which was then refused
                # -- "failed to reserve container name" -- with nothing a
                # tenant could read. The one that had exited has all it
                # wrote: the layer was copied, not moved.
                try:
                    self._remove_container(unstarted)
                except Exception as gone:
                    LOG.warning('The replacement %(new)s of container '
                                '%(uuid)s did not start and could not be '
                                'removed: %(err)s',
                                {'new': unstarted, 'uuid': container.uuid,
                                 'err': gone})
        self._remove_container(dead)
        if carried:
            LOG.info('Container %(uuid)s had exited and was restarted as '
                     '%(new)s in place of %(old)s with its writable layer '
                     'carried over',
                     {'uuid': container.uuid,
                      'new': container.container_id, 'old': dead})
            container.status_reason = None
        else:
            LOG.warning('Container %(uuid)s had exited and was rebuilt as a '
                        'new instance %(new)s in place of %(old)s; anything '
                        'written inside the container itself did not survive',
                        {'uuid': container.uuid,
                         'new': container.container_id, 'old': dead})
            container.status_reason = self.REBUILT_REASON

    # --- commit ----------------------------------------------------------
    #
    # Both of these run in a process of their own; see commit_cli for why
    # (a streaming read never returns under eventlet). Everything they
    # need travels as JSON on that process's stdin, including a registry
    # password, which on a command line would be a password in `ps`.

    _CLI = 'zun.container.cri.commit_cli'

    def _run_commit_cli(self, request):
        request.setdefault('address', CONF.cri_containerd_address)
        request.setdefault('namespace', self._CTRD_NS[0][1])
        request.setdefault('snapshotter', self._snapshotter_name())
        out, err = utils.execute(sys.executable, '-m', self._CLI,
                                 process_input=json.dumps(request),
                                 timeout=CONF.cri_push_timeout)
        try:
            answer = json.loads(out)
        except ValueError:
            raise exception.ZunException(_(
                'the commit helper said nothing that could be read: %s')
                % (err or out or '')[:200])
        if 'error' in answer:
            raise exception.ZunException(_('%s') % answer['error'])
        return answer

    def commit(self, context, container, repository=None, tag=None,
               message=None, author=None, changes=None, pause=None):
        """Make an image of what this container has written.

        Recorded in containerd's own image store rather than kept aside,
        because that is where the push looks for it and where anything
        else on this node would look for it too.
        """
        name = '%s:%s' % (repository, tag or 'latest')
        if changes:
            # Checked here, where a refusal reaches the caller, rather
            # than in the helper process.
            try:
                cri_commit.apply_changes({}, changes)
            except ValueError as exc:
                raise exception.Invalid(_('Cannot commit: %s') % exc)
        layer_image = workdir = None
        try:
            source, size = self._writable_layer_of(container.container_id)
        except Exception as e:
            # Not known: the diff service is asked, as before.
            LOG.debug('Could not look at the writable layer of %(id)s: '
                      '%(err)s', {'id': container.uuid, 'err': e})
            source = size = None
        if isinstance(source, str) and isinstance(size, int):
            # A filesystem in a file, which containerd's diff service is
            # refused: the layer is made from a copy of it (and see
            # settle_for_commit).
            layer_image = source
            workdir = os.path.join(os.path.dirname(os.path.dirname(
                os.path.dirname(source))), 'zun-commit')
        request = {
            'message': message, 'author': author,
            'changes': list(changes or []),
            'started_with': self._started_with(container),
            'layer_image': layer_image, 'workdir': workdir,
            'action': 'commit', 'name': name, 'uuid': container.uuid,
            'snapshotter': self._snapshotter_of(container.container_id),
            'container_id': container.container_id,
            'image': self._image_it_runs(container),
            'source': self._source_repository(container.image)}
        made = self._run_commit_cli(dict(request))
        if made.get('missing'):
            self._fetch_layers(container, request['image'], made['missing'])
            made = self._run_commit_cli(dict(request))
            if made.get('missing'):
                raise exception.ZunException(self._NO_LAYERS)
        # As dockerd answers it. The digest is the registry's id of it too.
        return {'Id': made['digest']}

    @staticmethod
    def _started_with(container):
        """What the container was given in place of its image's config."""
        given = {}
        if container.entrypoint:
            given['entrypoint'] = [str(p) for p in container.entrypoint]
        if container.command:
            given['command'] = [str(p) for p in container.command]
        if container.environment:
            given['environment'] = {
                str(k): str(v) for k, v in container.environment.items()
                if v is not None}
        if container.labels:
            given['labels'] = {str(k): str(v)
                               for k, v in container.labels.items()}
        if container.exposed_ports:
            given['exposed_ports'] = [str(p) for p in container.exposed_ports]
        if container.workdir:
            given['workdir'] = str(container.workdir)
        if container.user:
            given['user'] = str(container.user)
        return given

    _NO_LAYERS = _('Cannot commit: the layers of the image the container '
                   'runs are not on the node, and could not be fetched')

    def _fetch_layers(self, container, image, manifest):
        """Fetch what the node lacks of an image it runs.

        From where it was pulled, by the digest of its manifest, so that it
        is the same image whatever its tag names by now.
        """
        host = username = password = None
        images = image_cache.for_container(container)
        if images is not None:
            project = images.credential(container)
            host, username, password = (project.host, project.username,
                                        project.password)
        else:
            registry = image_cache.registry_of(container)
            if registry is not None:
                host, username, password = (
                    utils.registry_host(registry.domain), registry.username,
                    registry.password)
        known = self.image_stub.ImageStatus(api_pb2.ImageStatusRequest(
            image=api_pb2.ImageSpec(image=image))).image
        repositories = [name.partition('@')[0] for name in known.repo_digests]
        # Another tenant's can be among them; this one's project comes first.
        repositories.sort(key=lambda name: container.project_id not in name)
        for repository in repositories:
            # Only to the registry it is for.
            own = host and repository.partition('/')[0] == host
            try:
                self._run_commit_cli({
                    'action': 'fetch',
                    'name': '%s@%s' % (repository, manifest),
                    'username': username if own else None,
                    'password': password if own else None,
                    'insecure': CONF.cri_registry_insecure,
                    'hosts_dir': CONF.cri_registry_hosts_dir,
                    'timeout': CONF.cri_push_timeout})
                return
            except Exception as e:
                LOG.warning('Could not fetch the layers of %(image)s from '
                            '%(repository)s: %(err)s',
                            {'image': manifest, 'repository': repository,
                             'err': e})
        raise exception.ZunException(self._NO_LAYERS)

    def settle_for_commit(self, context, container):
        """Have a running container put what it wrote on its disk.

        Before it is paused, and before its writable layer is copied
        from under the machine it runs in: what the guest's kernel still
        holds is not in the file. An image without a `sync` is committed
        as a machine switched off would have left it.
        """
        try:
            self._exec_in_container(container.container_id, ['sync'],
                                    CONF.cri_exec_timeout)
        except Exception as e:
            LOG.debug('Could not sync %(id)s before its commit: %(err)s',
                      {'id': container.uuid, 'err': e})

    def _image_it_runs(self, container):
        """The image the container was made from, as containerd has it.

        By its id, where the runtime says it: the name on the record is
        the one the tenant gave, and an image pulled through a mirror or
        a cache is in the store under that one's name and by its id, not
        under the tenant's -- so a commit could not find what to build on.
        """
        try:
            status = self.runtime_stub.ContainerStatus(
                api_pb2.ContainerStatusRequest(
                    container_id=container.container_id)).status
            image_id = status.image_id or ''
        except Exception as e:
            LOG.debug('Could not read the image of %(id)s: %(err)s',
                      {'id': container.uuid, 'err': e})
            image_id = ''
        if not isinstance(image_id, str) or not image_id:
            return container.image
        return image_id if ':' in image_id else 'sha256:' + image_id

    def push_image(self, context, repo, tag, registry, image_driver):
        """Send a committed image where its name says it belongs.

        The docker driver hands this to the docker daemon; there is none
        here. The blobs are in containerd's content store, so they go to
        the registry from there -- all but the ones it already has,
        which for a commit is nearly all of them.
        """
        tag = tag or 'latest'
        host, _sep, _path = repo.partition('/')
        if not _sep or ('.' not in host and ':' not in host):
            raise exception.Invalid(_(
                'Cannot push %s: its name does not say which registry it '
                'belongs to') % repo)
        answer = self._run_commit_cli({
            'action': 'push', 'name': '%s:%s' % (repo, tag),
            'username': getattr(registry, 'username', None),
            'password': getattr(registry, 'password', None),
            'insecure': CONF.cri_registry_insecure,
            'hosts_dir': CONF.cri_registry_hosts_dir,
            'timeout': CONF.cri_push_timeout})
        LOG.info('Pushed %s', answer['name'])

    @staticmethod
    def _source_repository(container_image):
        """Where a blob might already be, for the registry to mount from.

        Only meaningful within one registry, and only a hint: a refused
        mount costs one request and the bytes go the long way.
        """
        if not container_image:
            return None
        _host, _sep, path = container_image.partition('/')
        return path.split(':')[0] if _sep else None

    # --- security groups -------------------------------------------------
    #
    # A container's security groups live on its neutron ports, not in the
    # runtime: the CRI has no notion of them and never sees one. The docker
    # driver reaches them through kuryr, which is the thing that owns its
    # ports; this driver made its ports itself, so it edits them itself.

    def _ports_of(self, container):
        """Every neutron port this container was given."""
        ports = set()
        for addresses in (container.addresses or {}).values():
            for address in addresses:
                if address.get('port'):
                    ports.add(address['port'])
        return ports

    def _change_security_groups(self, context, container, security_group,
                                add):
        wanted = self._ports_of(container)
        if not wanted:
            raise exception.ZunException(_(
                'Container %s has no port to carry a security group')
                % container.uuid)
        group_ids = utils.get_security_group_ids(
            context, [security_group], project_id=container.project_id)
        neutron_api = neutron.NeutronAPI(context)
        for port_id in wanted:
            port = neutron_api.get_neutron_port(port_id)
            groups = list(port.get('security_groups') or [])
            for group_id in group_ids:
                if add:
                    if group_id not in groups:
                        groups.append(group_id)
                elif group_id in groups:
                    groups.remove(group_id)
            LOG.info('%(verb)s security group %(group)s %(prep)s port '
                     '%(port)s of container %(container)s',
                     {'verb': 'Adding' if add else 'Removing',
                      'group': group_ids, 'prep': 'to' if add else 'from',
                      'port': port_id, 'container': container.uuid})
            neutron_api.update_port(port_id, {'port': {
                'security_groups': groups}}, admin=True)

    def add_security_group(self, context, container, security_group):
        self._change_security_groups(context, container, security_group,
                                     add=True)

    def remove_security_group(self, context, container, security_group):
        self._change_security_groups(context, container, security_group,
                                     add=False)

    # --- docker cp -------------------------------------------------------
    #
    # The CRI has no copy call, and on this driver there is no host path to
    # write instead: a kata container's filesystem is inside the virtual
    # machine, reachable only by running something in it. So both
    # directions go through an exec running tar, which is what the guest
    # already has.

    @staticmethod
    def _split_path(path):
        """A path as tar wants it: the directory to work in, and what in it."""
        cleaned = posixpath.normpath(path.rstrip('/') or '/')
        if cleaned == '/':
            return '/', '.'
        return posixpath.dirname(cleaned) or '/', posixpath.basename(cleaned)

    @_copy_needs_it_running
    def get_archive(self, context, container, path, stat_only=False):
        """`docker cp` reading, as a tar stream plus what docker calls stat.

        Bounded by what one synchronous exec can hand back in a single
        reply, which is a limit docker's own copy does not have. Said as
        a refusal when it is hit rather than returning a truncated
        archive: half a tar restores as a corrupt tree.
        """
        directory, name = self._split_path(path)
        stat = self._stat_in_container(container, path)
        if stat_only:
            return b'', stat
        limit = CONF.compute.archive_max_mb
        try:
            exit_code, out, err = self._exec_as_docker(
                container.container_id,
                ['tar', '-cf', '-', '-C', directory, name],
                CONF.cri_archive_timeout)
        except grpc.RpcError as e:
            if e.code() != grpc.StatusCode.RESOURCE_EXHAUSTED:
                raise
            # The runtime keeps the first 16 MiB a command writes and
            # then cannot send them: its reply may be no larger.
            exit_code, out = None, None
        if out is None or len(out) > limit * units.Mi:
            raise exception.ArchiveTooLarge(path=path, limit=limit)
        if exit_code != 0:
            raise exception.Invalid(_('Could not read %(path)s: %(err)s')
                                    % {'path': path,
                                       'err': (err or out or b'').decode(
                                           'utf-8', 'replace').strip()[:200]})
        return out, stat

    def _stat_in_container(self, container, path):
        """docker's stat for a path, read with the tools the image has."""
        exit_code, out, err = self._exec_as_docker(
            container.container_id,
            ['sh', '-c',
             "stat -c '%s|%f|%Y|%N' " + shlex.quote(path)],
            CONF.cri_exec_timeout)
        if exit_code == 127:
            # No shell, or one without a stat: not a word on the path.
            raise exception.Invalid(_('Could not read %(path)s: %(err)s')
                                    % {'path': path,
                                       'err': (err or b'').decode(
                                           'utf-8', 'replace').strip()[:200]})
        if exit_code != 0:
            raise exception.Invalid(_('No such file or directory: %s') % path)
        fields = out.decode('utf-8', 'replace').strip().split('|')
        size, mode, mtime = fields[0], fields[1], fields[2]
        link = ''
        if len(fields) > 3 and '->' in fields[3]:
            link = fields[3].split('->', 1)[1].strip().strip("'")
        mode = int(mode, 16)
        return {'name': posixpath.basename(path.rstrip('/')) or '/',
                'size': int(size),
                # As docker writes a mode: the permission bits, and what
                # the file is in bits of its own.
                'mode': (mode & 0o777) | _GO_TYPE_BITS.get(
                    stat_lib.S_IFMT(mode), 0),
                'mtime': datetime.datetime.fromtimestamp(
                    int(mtime), datetime.timezone.utc).strftime(
                        '%Y-%m-%dT%H:%M:%SZ'),
                'linkTarget': link}

    #: How much of the archive travels in one exec. The chunk rides in
    #: the command itself, and a command has a size the runtime will
    #: take: measured on this stack, 64 KiB of command works and 128 KiB
    #: comes back exit 7 with nothing on stderr -- a refusal that says
    #: nothing, which is the kind worth staying well clear of. 32 KiB of
    #: archive is about 44 KiB of command, half of what was seen to work.
    _PUT_CHUNK = 32 * 1024

    @_copy_needs_it_running
    def put_archive(self, context, container, path, data,
                    copy_uidgid=False, no_overwrite_dir_non_dir=False):
        """`docker cp` writing.

        Carried in through exec, in pieces, rather than on a stream.
        The synchronous exec has no stdin, and the streaming one cannot
        be told that stdin has ended: containerd offers only v4 of the
        protocol, which has no frame for it, so a `tar -xf -` on the
        other end waits for an end-of-file that never comes and the
        call hangs until its timeout.

        Each piece carries its own exit code, so a copy that fails
        says which part failed rather than leaving a half-written
        archive behind.
        """
        staged = '/tmp/.zun-put-%s' % uuidutils.generate_uuid()
        owners = []
        if copy_uidgid:
            # The files are to be the container's user's: podman asks it
            # with every copy, docker with `cp -a`. tar runs here as that
            # user, so not keeping the owners written in the archive is
            # the whole of it. (Refused until now, which refused every
            # `podman cp` into a container of this driver.)
            owners = ['-o']
        try:
            if no_overwrite_dir_non_dir:
                # What `docker cp` always asks, so refusing it refused
                # every copy. tar does not keep to it by itself -- it
                # puts a directory where a file was -- so it is looked
                # for before anything is written.
                self._refuse_dir_for_non_dir(container, path, data,
                                             staged + '.lst')
            self._stage(container, staged, data, path)
            self._run_or_raise(container, [
                'tar', '-xf', staged] + owners + ['-C', path], path)
        finally:
            try:
                self._exec_in_container(container.container_id,
                                        ['rm', '-f', staged,
                                         staged + '.lst'],
                                        CONF.cri_exec_timeout)
            except Exception as exc:                        # noqa: BLE001
                LOG.warning('Could not remove %(file)s from container '
                            '%(container)s: %(err)s',
                            {'file': staged, 'container': container.uuid,
                             'err': exc})

    def _stage(self, container, staged, data, path):
        """Write bytes to a file in the container, a piece at a time."""
        self._run_or_raise(container, ['rm', '-f', staged], path)
        for start in range(0, len(data), self._PUT_CHUNK):
            chunk = base64.b64encode(
                data[start:start + self._PUT_CHUNK]).decode()
            self._run_or_raise(container, [
                'sh', '-c', 'printf %%s %s | base64 -d >> %s'
                % (shlex.quote(chunk), shlex.quote(staged))], path)

    #: Reads "d name" and "f name" lines and names the first that would
    #: put a directory where something else is, or the other way round.
    _DIR_FOR_NON_DIR = (
        'cd "$1" 2>/dev/null || exit 0; '
        'while IFS= read -r l; do t=${l%% *}; p=${l#* }; '
        'if [ "$t" = d ]; then '
        'if [ -e "$p" ] && [ ! -d "$p" ]; then echo "$p"; exit 3; fi; '
        'elif [ -d "$p" ] && [ ! -L "$p" ]; then echo "$p"; exit 3; fi; '
        'done < "$2"; exit 0')

    def _refuse_dir_for_non_dir(self, container, path, data, listing):
        try:
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                members = archive.getmembers()
        except tarfile.TarError as e:
            raise exception.Invalid(_('Not a tar archive: %s') % e)
        lines = []
        for member in members:
            name = posixpath.normpath(member.name).lstrip('/')
            if name in ('', '.'):
                continue
            if '\n' in name:
                raise exception.Invalid(_(
                    'A name in the archive has a line break in it'))
            lines.append(('d ' if member.isdir() else 'f ') + name)
        if not lines:
            return
        names = ('\n'.join(lines) + '\n').encode('utf-8', 'surrogateescape')
        self._stage(container, listing, names, path)
        code, out, _err = self._exec_in_container(
            container.container_id,
            ['sh', '-c', self._DIR_FOR_NON_DIR, 'sh', path, listing],
            CONF.cri_archive_timeout)
        if code == 3:
            raise exception.Invalid(_(
                'Cannot overwrite a directory with a non-directory, or the '
                'other way round: %s') % (out or b'').decode(
                    'utf-8', 'replace').strip()[:200])

    def _run_or_raise(self, container, argv, path):
        exit_code, out, err = self._exec_as_docker(
            container.container_id, argv, CONF.cri_archive_timeout)
        if exit_code != 0:
            raise exception.Invalid(_('Could not write to %(path)s: %(err)s')
                                    % {'path': path,
                                       'err': (err or out or b'').decode(
                                           'utf-8', 'replace').strip()[:200]})

    def _snapshotter_of(self, container_id):
        """The snapshotter that holds a container's writable layer.

        As the runtime noted it when it made the container: runtimes on one
        node may each have their own.
        """
        if CONF.cri_snapshotter:
            return CONF.cri_snapshotter
        try:
            info = self.runtime_stub.ContainerStatus(
                api_pb2.ContainerStatusRequest(container_id=container_id,
                                               verbose=True)).info
            named = json.loads(info['info'])['snapshotter']
        except (grpc.RpcError, ValueError, KeyError, TypeError) as e:
            LOG.warning('Could not read the snapshotter of %(id)s: %(err)s',
                        {'id': container_id, 'err': e})
            named = None
        return named or self._snapshotter_name()

    def _writable_layer_of(self, snapshot_key):
        """Where a snapshot's writable layer lives, and in what shape.

        Asked of the snapshot service rather than derived from a path
        convention: the mount options are the contract, the directory
        layout under /var/lib/containerd is not.

        There are two shapes, and which one you get is the snapshotter's
        choice:

        * a *directory*, named by the overlay's upperdir= option. This is
          overlayfs, and erofs when it was not asked to bound the layer.
        * an *image*, a fixed-size filesystem in a file, which is how erofs
          bounds a layer at all: the size is the file's size. The overlay
          still names an upperdir, but inside that image and as a template
          (`{{ mount 0 }}/upper`) that only the mount manager fills in, and
          only while the mount is live. Neither snapshot is live when a
          container is being replaced, so there the image is the only
          handle that exists -- reading upperdir= would hand back the
          template itself, which is how this was found: the copy ran as
          `cp -a {{ mount 0 }}/upper/. {{ mount 0 }}/upper`.

        Returns (path, size), size being None for a directory and the
        bound in bytes for an image.
        """
        response = self.snapshot_stub.Mounts(
            snapshots_pb2.MountsRequest(
                snapshotter=self._snapshotter_of(snapshot_key),
                key=snapshot_key),
            metadata=self._CTRD_NS)
        upperdir = None
        for mount in response.mounts:
            if mount.type.startswith('mkfs/'):
                size = None
                for option in mount.options:
                    if option.startswith(_MKFS_SIZE_OPTION):
                        size = int(option[len(_MKFS_SIZE_OPTION):])
                return mount.source, size
            for option in mount.options:
                if option.startswith('upperdir='):
                    upperdir = option[len('upperdir='):]
        if upperdir and not upperdir.startswith('{{'):
            return upperdir, None
        return None, None

    def _carry_writable_layer(self, dead, replacement):
        """Copy what a dead incarnation wrote into its replacement.

        Both writable layers are upper directories of the same overlay
        image chain, so copying one into the other -- whiteouts and all,
        which is what -a preserves -- gives the replacement exactly the
        filesystem the dead container had when it stopped. Kata does not
        change this: the guest writes through virtiofs into this same
        host directory.

        Best effort by design: the fallback is what this driver always
        did -- a fresh container from the image, said out loud in the
        status reason -- so a failure here loses no ground, and the
        caller uses the return value to say which of the two happened.
        """
        try:
            source, source_size = self._writable_layer_of(dead)
            target, target_size = self._writable_layer_of(replacement)
            if not source or not target:
                LOG.warning('No writable layer found to carry from %(old)s '
                            'to %(new)s: snapshotter %(snap)s named neither '
                            'a directory nor an image',
                            {'old': dead, 'new': replacement,
                             'snap': self._snapshotter_of(replacement)})
                return False
            if (source_size is None) != (target_size is None):
                LOG.warning('Not carrying the writable layer from %(old)s to '
                            '%(new)s: one is a directory and the other an '
                            'image, so the node was reconfigured between the '
                            'two', {'old': dead, 'new': replacement})
                return False
            if source_size is None:
                utils.execute('cp', '-a', source + '/.', target)
                return True
            if source_size != target_size:
                # A layer bound at one size cannot be poured into another:
                # larger would hand the container past the disk it was
                # granted, smaller would not hold what it already wrote.
                LOG.warning('Not carrying the writable layer from %(old)s to '
                            '%(new)s: it is bound at %(old_size)d bytes and '
                            'the replacement at %(new_size)d',
                            {'old': dead, 'new': replacement,
                             'old_size': source_size,
                             'new_size': target_size})
                return False
            # The image *is* the layer, filesystem and all, and the mount
            # handler that would have made one leaves an image that already
            # exists alone -- so copying it over is the whole carry.
            utils.execute('cp', '-a', '--sparse=always', source, target)
            return True
        except Exception as e:
            LOG.warning('Could not carry the writable layer of %(old)s '
                        'into %(new)s: %(err)s',
                        {'old': dead, 'new': replacement, 'err': e})
            return False

    def _image_it_was_made_of(self, container_id):
        """The image of a container, by its id on this node, or None.

        docker starts a container again from what is there. Asking the
        registry instead failed the start when the tag had been removed or
        the registry was down, and ran another image under what the
        container had written when the tag had moved on.

        None if the node has it no longer, or cannot say.
        """
        try:
            response = self.runtime_stub.ListContainers(
                api_pb2.ListContainersRequest(
                    filter=api_pb2.ContainerFilter(id=container_id)))
            for found in response.containers:
                if found.image_ref and self.local_image_id(found.image_ref):
                    return found.image_ref
        except grpc.RpcError as e:
            LOG.warning('Could not read which image %(id)s was made of: '
                        '%(err)s', {'id': container_id, 'err': e})
        return None

    def _disk_size_of(self, container_id):
        """The bytes a container was allowed to write, or None.

        What it wrote is carried only into a layer of the same size.
        """
        try:
            return self._writable_layer_of(container_id)[1]
        except grpc.RpcError as e:
            LOG.warning('Could not read the disk size of %(id)s: %(err)s',
                        {'id': container_id, 'err': e})
            return None

    def _attempt_of(self, container_id):
        """Which incarnation the runtime thinks this container is."""
        try:
            response = self.runtime_stub.ListContainers(
                api_pb2.ListContainersRequest(
                    filter=api_pb2.ContainerFilter(id=container_id)))
            if response.containers:
                return response.containers[0].metadata.attempt
        except grpc.RpcError as e:
            LOG.debug('Could not read the attempt number of %(id)s: %(err)s',
                      {'id': container_id, 'err': e})
        return 0

    def reboot(self, context, container, timeout=None):
        """Stop it, then start it again.

        The runtime has no reboot of its own, and on this driver the second
        half is not a plain start: an exited CRI container cannot be started,
        so it is rebuilt inside its sandbox. That is also why the address
        survives a reboot -- it was never the container's.
        """
        self.stop(context, container, timeout)
        return self.start(context, container)

    # containerd looks in this namespace for anything the CRI created. Without
    # the header it looks in the default one, finds nothing, and reports a
    # running container as not found.
    _CTRD_NS = (('containerd-namespace', 'k8s.io'),)

    def pause(self, context, container):
        """Freeze the container.

        ⚠️ Frozen, not released. This is the freezer cgroup, applied inside the
        guest by the kata agent, so from the host nothing changes at all: the
        VMM still holds the whole of the guest's memory and the placement claim
        does not move. CPU time stops being spent; nothing is given back. A
        product calling this "pause" should not let anyone read it as "stops
        costing money".

        Not a divergence from the docker driver: it freezes too, and gives
        back just as little. The same note is on both, because finding it on
        one of them reads as a fault of that one.
        """
        self.task_stub.Pause(
            tasks_pb2.PauseTaskRequest(container_id=container.container_id),
            metadata=self._CTRD_NS)
        container.status = consts.PAUSED
        container.status_reason = None
        return container

    def unpause(self, context, container):
        self.task_stub.Resume(
            tasks_pb2.ResumeTaskRequest(container_id=container.container_id),
            metadata=self._CTRD_NS)
        container.status = consts.RUNNING
        container.status_reason = None
        return container

    def kill(self, context, container, signal=None):
        """Send a signal to the container's process.

        Through containerd's task service rather than the CRI, which has no
        call for this: StopContainer would answer a SIGHUP asking a server to
        reload its configuration by killing the workload.
        """
        owners = (_signal_number(signal) in self.ENDS_A_PROCESS
                  and getattr(container, 'container_type', None) ==
                  consts.TYPE_CONTAINER)
        try:
            self._signal(container, signal)
        except grpc.RpcError:
            # No process to signal: the run ended by itself in the
            # moment before. dockerd marks the container as stopped by
            # hand before it sends anything, so that exit is the last
            # one there too; here the policy brought the container back
            # and the kill was never answered.
            if not (owners and self._has_exited(container)):
                raise
            ended = True
        else:
            ended = owners and self._exited_within(container,
                                                   self.KILLED_WITHIN)
        if ended:
            # dockerd's kill tells the container's monitor to let the
            # next exit be the last, whatever its restart policy. The
            # runtime here reports that exit like any other, and the
            # policy kept in this driver brought the container back:
            # a kill did nothing that lasted, and a client waiting for
            # the container to be gone waited for good. Marked as a stop
            # of the owner's is, while this operation still holds the
            # container and the sweep leaves it alone.
            container.status = consts.STOPPED
            container.status_reason = None
            self._record_exit_code(container)
            container.status_detail = self.STOPPED_BY_OWNER
        elif owners:
            # Still running: a process may take longer to obey than a
            # kill can wait. Its exit was taken for one of its own, and
            # an `always` container that took twenty seconds over a TERM
            # was started again.
            container.status_detail = self.ENDS_WITH_ITS_NEXT_EXIT
        return container

    #: The signals a process is ended with, whose exit a kill waits for:
    #: one sent to be handled (HUP to read a configuration again) ends
    #: nothing, and waiting on it would hold the container for nothing.
    ENDS_A_PROCESS = frozenset(int(s) for s in (
        signal.SIGKILL, signal.SIGTERM, signal.SIGINT, signal.SIGQUIT))

    #: Seconds a kill waits for that exit. One that takes longer is seen
    #: by the sweep, as an exit of the container's own.
    KILLED_WITHIN = 10

    def _has_exited(self, container):
        try:
            resp = self.runtime_stub.ContainerStatus(
                api_pb2.ContainerStatusRequest(
                    container_id=container.container_id))
        except grpc.RpcError:
            return False
        return resp.status.state == api_pb2.CONTAINER_EXITED

    def _signal(self, container, signal_name):
        number = _signal_number(signal_name)
        self.task_stub.Kill(
            tasks_pb2.KillRequest(container_id=container.container_id,
                                  signal=number, all=False),
            metadata=self._CTRD_NS)
        return number

    def resize(self, context, container, height, weight):
        """Leave the size for the container's session to pass on.

        As for an exec: the size travels inside the session, and is set
        from outside one by docker's clients. A terminal nobody is
        attached to has nobody to draw for, and is sized when somebody
        is.
        """
        try:
            sizes.tell(sizes.root(CONF.cri_log_root), container.uuid,
                       height, weight)
        except ValueError as e:
            raise exception.Invalid(_('Cannot size that terminal: %s') % e)
        return container

    def resize_at_start(self, context, container, height, width):
        """The same, for `docker run -it`: it sizes before it starts."""
        self.resize(context, container, height, width)

    def _refuse_on_a_running_sandbox(self, container, verb):
        """Refuse to change the networks of a container that is running.

        A sandbox has its interfaces from when it was made, and the
        runtime interface has no call that gives it another. In the words
        the docker driver refuses a VM runtime with, which is what an
        owner did before: stopped, the same request works.
        """
        if container.status in (consts.CREATED, consts.STOPPED):
            return
        raise exception.Invalid(_(
            "Cannot %(verb)s a network on container %(container)s while it "
            "is %(status)s: it runs under the %(runtime)s runtime, whose "
            "interfaces are fixed when its sandbox boots. Stop the "
            "container, %(verb)s the network, and start it again.")
            % {'verb': verb, 'container': container.uuid,
               'status': (container.status or 'busy').lower(),
               'runtime': self._runtime_of(container)})

    def network_attach(self, context, container, requested_network):
        """Give a container that is not running another network.

        Put on its record, with a port of its own. The sandbox it has was
        made without it, and one with every network on the record is made
        as the container starts (see _move_to_a_new_sandbox).
        """
        self._refuse_on_a_running_sandbox(container, 'attach')
        network = requested_network['network']
        if network in (container.addresses or {}):
            raise exception.ZunException(_(
                'Container %(container)s has already connected to the '
                'network %(network)s.')
                % {'container': container.uuid, 'network': network})
        security_group_ids = utils.get_security_group_ids(
            context, container.security_groups,
            project_id=container.project_id)
        addresses, _port = neutron.NeutronAPI(context).create_or_update_port(
            container, network, requested_network, consts.DEVICE_OWNER_ZUN,
            security_group_ids, set_binding_host=True)
        container.addresses = dict(container.addresses or {},
                                   **{network: addresses})
        container.save(context)

    def network_detach(self, context, container, network):
        """Take a network from a container that is not running."""
        self._refuse_on_a_running_sandbox(container, 'detach')
        addresses = dict(container.addresses or {})
        if network not in addresses:
            raise exception.ZunException(_(
                'Container %(container)s is not connected to the network '
                '%(network)s.')
                % {'container': container.uuid, 'network': network})
        if len(addresses) == 1:
            raise exception.Invalid(_(
                'Container %s has no other network: a sandbox cannot be '
                'made with none') % container.uuid)
        ports = {a['port'] for a in addresses[network]}
        ours = {a['port'] for a in addresses[network]
                if not a.get('preserve_on_delete')}
        neutron.NeutronAPI(context).delete_or_unbind_ports(ports, ours)
        del addresses[network]
        container.addresses = addresses
        container.save(context)

    @staticmethod
    def _sandbox_is_behind(container):
        """Whether the record has networks the sandbox was made without.

        Or the other way round. Told from what the sandbox was given, kept
        with the container, against the ports on its record. The storage
        interface is no network of the tenant and is on no record of it.
        """
        state = (container.cni_metadata or {}).get(consts.CNI_METADATA_VIF)
        if not isinstance(state, dict):
            return False
        try:
            data = state['versioned_object.data']
            given = {data['default_vif']['versioned_object.data']['id']}
            for name, vif in (data.get('additional_vifs') or {}).items():
                if name != storage_network.IFNAME:
                    given.add(vif['versioned_object.data']['id'])
        except (KeyError, TypeError):
            return False
        recorded = {a['port'] for addrs in (container.addresses or {}).values()
                    for a in addrs if a.get('port')}
        return bool(recorded) and recorded != given

    def _sandbox_attempt(self, sandbox):
        try:
            response = self.runtime_stub.ListPodSandbox(
                api_pb2.ListPodSandboxRequest(
                    filter=api_pb2.PodSandboxFilter(id=sandbox)))
            if response.items:
                return response.items[0].metadata.attempt
        except grpc.RpcError as e:
            LOG.debug('Could not read the attempt number of sandbox '
                      '%(id)s: %(err)s', {'id': sandbox, 'err': e})
        return 0

    def _move_to_a_new_sandbox(self, context, container):
        """Make a container again, in a sandbox with the networks it has now.

        The one it is in is stopped first, which is what lets go of its
        interfaces: the ports are the same ones, and cannot be plugged
        twice. It is removed last. A stopped sandbox still holds what its
        container wrote, and that is copied into the new one before it
        goes. Both exist for that long, which the runtime allows of two
        attempts of one sandbox.

        Failing part way, the container keeps the id it had and its record
        is still ahead of any sandbox, so the next start does this again.
        """
        old = container.container_id
        old_sandbox = self._sandbox_of(container)
        attempt = self._attempt_of(old) + 1
        if old_sandbox is not None:
            self._stop_sandbox(old_sandbox)
        volmaps = objects.VolumeMapping.list_by_container(context,
                                                          container.uuid)
        new_sandbox = None
        try:
            self._create_pod_sandbox(
                context, container, self._networks_on_record(container),
                labels={self.OWNER_LABEL: container.uuid},
                attempt=(self._sandbox_attempt(old_sandbox) + 1
                         if old_sandbox else 0))
            new_sandbox = container.container_id
            self._create_container(
                context, container, container,
                {container.uuid: volmaps} if volmaps else {},
                start=False, attempt=attempt, instead_of=old)
        except Exception:
            with excutils.save_and_reraise_exception():
                if new_sandbox is not None:
                    try:
                        self._remove_sandbox(new_sandbox)
                    except Exception as e:
                        LOG.warning('Could not remove sandbox %(id)s, made '
                                    'for container %(uuid)s and left without '
                                    'it: %(err)s',
                                    {'id': new_sandbox,
                                     'uuid': container.uuid, 'err': e})
                container.container_id = old
        carried = self._carry_writable_layer(old, container.container_id)
        if old_sandbox is not None:
            # Not _delete_sandbox: that also lets go of the cgroup the new
            # sandbox is in, which is named for the container and not for
            # either sandbox.
            try:
                self._remove_sandbox(old_sandbox)
            except Exception as e:
                LOG.warning('Could not remove sandbox %(id)s, which '
                            'container %(uuid)s has left: %(err)s',
                            {'id': old_sandbox, 'uuid': container.uuid,
                             'err': e})
        LOG.info('Container %(uuid)s was moved to sandbox %(new)s for the '
                 'networks it has now; its writable layer was %(carried)s',
                 {'uuid': container.uuid, 'new': new_sandbox,
                  'carried': 'carried over' if carried else 'not carried'})
        container.status_reason = None if carried else self.REBUILT_REASON
        container.save(context)

    def _task_status(self, container_id):
        """What containerd says the task is doing, or None if it cannot say."""
        try:
            response = self.task_stub.Get(
                tasks_pb2.GetRequest(container_id=container_id),
                metadata=self._CTRD_NS)
        except grpc.RpcError as e:
            LOG.debug('Could not read task state of %(id)s: %(err)s',
                      {'id': container_id, 'err': e})
            return None
        return response.process.status

    def update(self, context, container):
        """Apply changed cpu and memory limits to a running container."""
        patch = container.obj_get_changes()
        if patch.get('cpu') is None and patch.get('memory') is None:
            return container
        # Fields not in the patch stay as the record holds them: a resource
        # update is the whole linux block, and sending memory alone would
        # reset cpu to zero -- unlimited -- on the way past.
        resources = cri_resources.linux_resources(
            patch.get('cpu', container.cpu),
            patch.get('memory', container.memory),
            container.swap)
        self.runtime_stub.UpdateContainerResources(
            api_pb2.UpdateContainerResourcesRequest(
                container_id=container.container_id,
                linux=api_pb2.LinuxContainerResources(**resources)))
        return container

    def stats(self, context, container):
        """What the container is using, in the shape the API documents.

        ⚠️ The runtime reports CPU as a counter of nanoseconds burned, not a
        rate, so a percentage cannot be read from one sample. Two samples a
        second apart give the rate honestly; a single sample divided by
        anything would be a number that looks like a percentage and is not.
        """
        first = self._container_stats(container.container_id)
        time.sleep(1)
        second = self._container_stats(container.container_id)

        # docker's scale: 100% is one CPU fully used, not a share of the
        # whole machine. Dividing by the host's core count answered on a
        # different scale from the docker driver -- the same load, reported
        # thirty-two times smaller on a thirty-two core host.
        cpu_percent = driver.cpu_percent_over_time(
            second['cpu_ns'], first['cpu_ns'],
            second['timestamp'] - first['timestamp'])

        mem_usage = second['memory'] / 1024 / 1024
        mem_limit = 0
        if container.memory:
            mem_limit = float(container.memory)
        mem_percent = (mem_usage / mem_limit * 100) if mem_limit else 0.0

        return {"CONTAINER": container.name,
                "CPU %": cpu_percent,
                "MEM USAGE(MiB)": mem_usage,
                "MEM LIMIT(MiB)": mem_limit,
                "MEM %": mem_percent,
                # The runtime accounts for the writable layer, not for block
                # reads and writes. Reporting its size here would put a real
                # number under a heading that means something else.
                # ⚠️ Genuinely unavailable, not merely unfetched: the CRI's
                # IoUsage carries pressure-stall figures and no byte counts,
                # and a kata container has no cgroup of its own on the host to
                # read them from -- containerd's own task metrics return only
                # pids, cpu and memory for one. Reporting the writable
                # layer's size here would put a real number under a heading
                # that means something else.
                #
                # "-- / --" rather than a zero, and spelled as docker's own
                # client spells an unavailable figure (cli/command/container
                # /formatter_stats.go): zero reads as an idle disk, which is
                # a claim nobody measured.
                "BLOCK I/O(B)": driver.NO_VALUE_PAIR,
                "NET I/O(B)": self._net_io(container)}


    def _net_io(self, container):
        """Bytes in and out of the capsule's network namespace.

        The counters belong to the sandbox rather than to a container: every
        container in a capsule shares one namespace, so there is one figure
        and it is the capsule's. ContainerStats has no network field at all --
        asking it was why this read "unavailable" for so long.

        Unreadable answers "--" for the same reason a missing block figure
        does: a zero here would be a claim that nothing crossed the link.
        """
        # The sandbox, resolved the way everything else here resolves it --
        # by owner label, falling back to the container's own listing. A
        # container id is not a sandbox id, and passing one where the other
        # belongs asks the runtime about something that does not exist.
        pod_id = self._sandbox_of(container)
        if not pod_id:
            return driver.NO_VALUE_PAIR
        try:
            resp = self.runtime_stub.PodSandboxStats(
                api_pb2.PodSandboxStatsRequest(pod_sandbox_id=pod_id))
        except grpc.RpcError as e:
            LOG.debug('No network figures for %(id)s: %(err)s',
                      {'id': pod_id, 'err': e})
            return driver.NO_VALUE_PAIR
        net = resp.stats.linux.network
        iface = net.default_interface
        if not net.HasField('default_interface'):
            return driver.NO_VALUE_PAIR
        return '%s / %s' % (iface.rx_bytes.value, iface.tx_bytes.value)

    def list_local_images(self):
        response = self.image_stub.ListImages(api_pb2.ListImagesRequest())
        out = []
        for img in response.images:
            if not img.id:
                continue
            out.append({
                'id': img.id,
                'tags': list(img.repo_tags),
                'size': int(img.size),
                # The runtime marks an image it must keep -- one a sandbox
                # is built from, typically. Asked rather than guessed.
                'pinned': bool(getattr(img, 'pinned', False)),
            })
        return out

    def local_image_id(self, ref):
        response = self.image_stub.ImageStatus(
            api_pb2.ImageStatusRequest(image=api_pb2.ImageSpec(image=ref)))
        return response.image.id or None

    def image_disk_path(self):
        if self._image_disk is None:
            response = self.image_stub.ImageFsInfo(
                api_pb2.ImageFsInfoRequest())
            for fs in response.image_filesystems:
                if fs.fs_id.mountpoint:
                    self._image_disk = fs.fs_id.mountpoint
                    break
        return self._image_disk

    def images_in_use(self):
        response = self.runtime_stub.ListContainers(
            api_pb2.ListContainersRequest())
        in_use = {c.image_ref for c in response.containers if c.image_ref}
        # A sandbox holds an image of its own, and it is not a container.
        sandboxes = self.runtime_stub.ListPodSandbox(
            api_pb2.ListPodSandboxRequest())
        for sandbox in sandboxes.items:
            ref = getattr(sandbox, 'image_ref', None)
            if ref:
                in_use.add(ref)
        return in_use

    def remove_local_image(self, image_id):
        self.image_stub.RemoveImage(
            api_pb2.RemoveImageRequest(image=api_pb2.ImageSpec(image=image_id)))

    def delete_image(self, context, img_id, image_driver=None):
        """Remove an image from this node.

        The same removal `docker rmi` reaches by another name; the
        runtime is asked, so an image still holding a container is
        refused by it rather than by a rule kept here.
        """
        try:
            self.remove_local_image(img_id)
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.NOT_FOUND:
                LOG.debug('Image %s was already gone', img_id)
                return
            raise

    # --- what this driver has no counterpart for ---------------------------
    #
    # Refused by name rather than left to the base class, which raises
    # NotImplementedError and reaches the caller as a server error --
    # the one answer that says neither what happened nor what to do.

    def create_image(self, context, repository, image_driver):
        raise exception.Invalid(_(
            'Committing to the image service is not available on this host: '
            'it stores containers through the CRI, which has no image '
            'service of its own. Commit to a name that includes a registry '
            'and the image is built and pushed there instead.'))

    def upload_image_data(self, context, image, tag, image_data,
                          image_driver):
        raise exception.Invalid(_(
            'Uploading an image to the image service is not available on '
            'this host; commit to a registry instead.'))

    def delete_committed_image(self, context, img_id, image_driver):
        raise exception.Invalid(_(
            'There is no image-service snapshot to delete on this host; '
            'a commit here goes to a registry.'))

    def create_network(self, context, neutron_net_id):
        raise exception.Invalid(_(
            'Networks are not created on this host: a container gets its '
            'interfaces from CNI when its sandbox boots, so there is '
            'nothing here to make in advance. Create the neutron network '
            'and give it to the container.'))

    def delete_network(self, context, network):
        raise exception.Invalid(_(
            'Networks are not deleted on this host: nothing was made here '
            'to delete. Delete the neutron network directly.'))

    def measure_writable_layers(self, context, containers):
        wanted = {c.container_id: c.uuid for c in containers
                  if c.container_id}
        if not wanted:
            return {}
        response = self.runtime_stub.ListContainerStats(
            api_pb2.ListContainerStatsRequest())
        found = {}
        for st in response.stats:
            uuid = wanted.get(st.attributes.id)
            if uuid is None:
                continue
            # The runtime accounts for the writable layer as a filesystem
            # of its own, which is exactly the figure wanted here.
            found[uuid] = int(st.writable_layer.used_bytes.value)
        return found

    def _container_stats(self, container_id):
        response = self.runtime_stub.ContainerStats(
            api_pb2.ContainerStatsRequest(container_id=container_id))
        st = response.stats
        return {'timestamp': st.cpu.timestamp,
                'cpu_ns': st.cpu.usage_core_nano_seconds.value,
                'memory': st.memory.working_set_bytes.value}

    def sample_capsules(self, context, capsules):
        wanted = {c.container_id: c.uuid for c in capsules if c.container_id}
        if not wanted:
            return {}
        try:
            sandboxes = self._sandbox_stats()
        except grpc.RpcError as exc:
            LOG.warning('Could not sample the capsules on this host: %s',
                        exc)
            return {}
        found = {}
        for sandbox in sandboxes:
            uuid = wanted.get(sandbox.attributes.id)
            if uuid is None:
                continue
            linux = sandbox.linux
            cpu_ns, cpu_basis = _sandbox_or_containers(
                linux, 'cpu', 'usage_core_nano_seconds',
                ('usage_core_nano_seconds',))
            if cpu_ns is None:
                # A sandbox the runtime has no accounting for yet.
                continue
            stamp = driver.reading_time(
                linux.cpu.timestamp if linux.HasField('cpu')
                else _latest_cpu_time(linux.containers))
            if stamp is None:
                # A stopped sandbox: zeros and no time are not a reading.
                continue
            reading = {
                'timestamp': stamp,
                'cpu': {'total_ns': cpu_ns,
                        'system_ns': None,
                        'online_cpus': os.cpu_count(),
                        'basis': cpu_basis},
            }
            memory, memory_basis = _sandbox_or_containers(
                linux, 'memory', 'working_set_bytes',
                ('working_set_bytes', 'available_bytes', 'usage_bytes'))
            if memory is not None:
                reading['memory'] = {'usage': memory, 'limit': None,
                                     'cache': None, 'basis': memory_basis}
            network = linux.network
            if network.HasField('default_interface'):
                interface = network.default_interface
                reading['networks'] = {interface.name or 'eth0': {
                    'rx_bytes': interface.rx_bytes.value,
                    'tx_bytes': interface.tx_bytes.value,
                    'rx_packets': None,
                    'tx_packets': None}}
            found[uuid] = reading
        return found

    def _sandbox_stats(self):
        """The statistics of every sandbox that has any to give.

        The runtime answers for all of them in one call, or for none:
        containerd refuses the whole call when it cannot load one sandbox's
        cgroup, as it cannot for a runc sandbox whose parent is a systemd
        slice. One tenant's sandbox must not leave the node unread, so then
        each is asked about alone, and one that still refuses is read from
        its containers, which the runtime can answer for.
        """
        try:
            return list(self.runtime_stub.ListPodSandboxStats(
                api_pb2.ListPodSandboxStatsRequest()).stats)
        except grpc.RpcError as exc:
            LOG.debug('Reading the sandboxes one by one: %s', exc)
        stats = []
        for sandbox in self.runtime_stub.ListPodSandbox(
                api_pb2.ListPodSandboxRequest()).items:
            if sandbox.state != api_pb2.SANDBOX_READY:
                continue
            try:
                stats.extend(self.runtime_stub.ListPodSandboxStats(
                    api_pb2.ListPodSandboxStatsRequest(
                        filter=api_pb2.PodSandboxStatsFilter(
                            id=sandbox.id))).stats)
            except grpc.RpcError:
                try:
                    stats.append(
                        self._sandbox_stats_of_containers(sandbox.id))
                except grpc.RpcError as exc:
                    LOG.debug('Could not read sandbox %(id)s: %(err)s',
                              {'id': sandbox.id, 'err': exc})
        return stats

    def _sandbox_stats_of_containers(self, sandbox_id):
        """A sandbox's statistics, as far as its containers can tell.

        No network figures: they are kept at the level that refused.
        """
        containers = self.runtime_stub.ListContainerStats(
            api_pb2.ListContainerStatsRequest(
                filter=api_pb2.ContainerStatsFilter(
                    pod_sandbox_id=sandbox_id))).stats
        return api_pb2.PodSandboxStats(
            attributes=api_pb2.PodSandboxAttributes(id=sandbox_id),
            linux=api_pb2.LinuxPodSandboxStats(
                containers=[c for c in containers if c.cpu.timestamp]))

    def sample_counters(self, context, containers):
        """One reading for every container asked about, in two calls.

        Taken when a caller asks -- stats, or a collector polling the
        host -- never on a schedule of zun's own. Whoever holds the
        previous reading computes the rate; a single sample carries no
        previous fields and inventing them would be a rate over an
        interval nobody asked about.

        Two calls rather than two per container: the runtime answers
        for everything it holds at once, and the network figures come
        from the sandboxes because the container-level messages have no
        network field at all.

        A container the runtime will not answer about is absent from
        the result, not zeroed -- zero is a claim that nothing was
        used, and the reader has no way to tell that from silence.
        """
        wanted = {c.container_id: c.uuid for c in containers
                  if c.container_id}
        if not wanted:
            return {}
        try:
            stats = self.runtime_stub.ListContainerStats(
                api_pb2.ListContainerStatsRequest()).stats
        except grpc.RpcError as exc:
            LOG.warning('Could not sample this host: %s', exc)
            return {}

        networks, processes = self._sandbox_figures()
        limits = {c.container_id: _memory_limit(c) for c in containers}
        online = os.cpu_count()
        found = {}
        for entry in stats:
            uuid = wanted.get(entry.attributes.id)
            if uuid is None:
                continue
            stamp = driver.reading_time(entry.cpu.timestamp)
            if stamp is None:
                # A stopped container, answered with zeros and no time.
                # Not a reading: a zero counter would claim it went back
                # to nothing.
                continue
            reading = {
                'timestamp': stamp,
                'cpu': {'total_ns': entry.cpu.usage_core_nano_seconds.value,
                        # The CRI reports what the container burned and
                        # not what the host did, so there is no system
                        # figure to pair it with. Absent rather than
                        # guessed: a reader that divides by it would be
                        # dividing by something invented here.
                        'system_ns': None,
                        'online_cpus': online},
                'memory': {'usage': entry.memory.working_set_bytes.value,
                           # Not in the runtime's statistics either, but
                           # known: it is what the container was made
                           # with. Without it a client has a usage and
                           # nothing to set it against.
                           'limit': limits.get(entry.attributes.id),
                           'cache': None},
            }
            sandbox = networks.get(entry.attributes.id)
            if sandbox:
                reading['networks'] = sandbox
            # No pids in the CRI's container statistics; its sandbox's
            # are counted, and are this container's where it is alone
            # in it. Left out otherwise, not reported as none running.
            if entry.attributes.id in processes:
                reading['pids'] = {
                    'current': processes[entry.attributes.id]}
            found[uuid] = reading
        return found

    def _sandbox_networks(self):
        """Network counters per container id: see _sandbox_figures."""
        return self._sandbox_figures()[0]

    def _sandbox_figures(self):
        """What only a sandbox is counted for, per container id.

        (network counters, process counts). The containers of one
        sandbox share its namespace, so the network figures belong to
        the sandbox and are attributed to each container in it. The
        process count is given only to a container that is alone in its
        sandbox: shared, it is nobody's. Best effort: a sandbox that
        cannot be read leaves its containers without, rather than with
        zeros.
        """
        try:
            sandboxes = self._sandbox_stats()
        except grpc.RpcError as exc:
            LOG.debug('No network figures for this host: %s', exc)
            return {}, {}
        by_sandbox = {}
        counted = {}
        for sandbox in sandboxes:
            linux = sandbox.linux
            try:
                if linux.HasField('process'):
                    counted[sandbox.attributes.id] = (
                        linux.process.process_count.value)
            except ValueError:
                pass
            network = sandbox.linux.network
            if not network.HasField('default_interface'):
                continue
            interface = network.default_interface
            by_sandbox[sandbox.attributes.id] = {
                interface.name or 'eth0': {
                    'rx_bytes': interface.rx_bytes.value,
                    'tx_bytes': interface.tx_bytes.value,
                    'rx_packets': None,
                    'tx_packets': None}}
        if not by_sandbox and not counted:
            return {}, {}
        # The statistics name the sandbox, and a counter has to be filed
        # under the container it is for.
        by_container = {}
        try:
            listed = self.runtime_stub.ListContainers(
                api_pb2.ListContainersRequest()).containers
        except grpc.RpcError as exc:
            LOG.debug('Could not map sandboxes to containers: %s', exc)
            return {}, {}
        held = collections.Counter(
            container.pod_sandbox_id for container in listed)
        processes = {}
        for container in listed:
            counters = by_sandbox.get(container.pod_sandbox_id)
            if counters:
                by_container[container.id] = counters
            if (container.pod_sandbox_id in counted and
                    held[container.pod_sandbox_id] == 1):
                processes[container.id] = counted[container.pod_sandbox_id]
        return by_container, processes

    def top(self, context, container, ps_args=None):
        """Processes, as the container itself sees them.

        There is no CRI call for this: the only vantage point on a kata
        sandbox is inside it, so this runs ps in the container and needs the
        image to carry one. An image without ps says so plainly rather than
        returning an empty list of processes.

        The api-ref fixes the answer as {"Titles": [...], "Processes":
        [[...]]} and it is the same answer whichever driver served it --
        a caller reads one API, not one driver. Returning ps output raw
        left every consumer to guess the shape from what it received.
        """
        if ps_args in (None, '', 'None'):
            # 'None' is what a client that sends none arrives as: the
            # API takes it from the query as it is written.
            argv = ['ps', '-ef']
        else:
            argv = ['ps'] + shlex.split(ps_args)
        exit_code, out, err = self._exec_in_container(
            container.container_id, argv, CONF.cri_exec_timeout)
        if exit_code != 0:
            raise exception.Invalid(_(
                'Could not list processes in the container: %s')
                % ((err or out or '').strip()[:200] or 'ps is not in the image'))
        return driver.process_table(out)

    def stop(self, context, container, timeout=None, signal=None):
        if not container.container_id:
            return container
        grace = int(timeout or CONF.docker.default_timeout)
        if signal:
            # The runtime interface stops with the image's STOPSIGNAL and
            # has no field for another, so the asked-for signal goes
            # through the task service first, the grace is waited out
            # here, and the stop that follows has nothing left to wait for.
            self._signal(container, signal)
            if self._exited_within(container, grace):
                grace = 0
        self.runtime_stub.StopContainer(api_pb2.StopContainerRequest(
            container_id=container.container_id,
            timeout=grace))
        container.status = consts.STOPPED
        container.status_reason = None
        self._record_exit_code(container)
        # The owner asked for this. Without the mark, the next look at the
        # runtime sees EXITED with a code and the restart policy would bring
        # back a container that was just told to stop.
        container.status_detail = self.STOPPED_BY_OWNER
        return container

    @staticmethod
    def _note_when_it_ended(container, said):
        """When the run ended, as the runtime has it, onto the record.

        The docker driver's finished_at. Nothing was recorded here, so a
        stopped container was shown the moment it was last looked at,
        and one its policy had brought back no end at all, where docker
        keeps the end of the run before through the run after. Left as
        it is where the runtime does not say.
        """
        try:
            ended = int(said.finished_at)
        except (TypeError, ValueError):
            return
        if ended <= 0:
            return
        container.finished_at = (
            datetime.datetime(1970, 1, 1)
            + datetime.timedelta(microseconds=ended // 1000))

    def _record_exit_code(self, container):
        """The code the container exited with, read as soon as it stopped.

        Without it the record keeps the code of the run before until the
        next sync reads the runtime, so the stop's own notification and the
        update saying it stopped carried a code the container never exited
        with: 0 where it was killed with 137. Only the code: status_detail
        stays the owner's mark, which kubezun reads. Never raises -- a code
        that cannot be read is left for the sync.
        """
        try:
            resp = self.runtime_stub.ContainerStatus(
                api_pb2.ContainerStatusRequest(
                    container_id=container.container_id))
            container.exit_code = int(resp.status.exit_code)
            self._note_when_it_ended(container, resp.status)
        except (grpc.RpcError, TypeError, ValueError) as e:
            LOG.debug('No exit code for %(id)s yet: %(err)s',
                      {'id': container.container_id, 'err': e})

    def show(self, context, container):
        """Refresh a container's state from the runtime."""
        if not container.container_id:
            return container
        if container.auto_remove and container.status == consts.DELETED:
            # Ended, and marked removed for it. The runtime keeps the dead
            # container until its record is collected, and read from there
            # it was Stopped again: a name `run --rm` had given back was
            # taken again for two seconds (production, 2026-12-28).
            return container
        try:
            return self._show_container(context, container)
        except exception.ZunException:
            if container.task_state:
                # ⚠️ An operation owns this container and is somewhere between
                # tearing down one incarnation and building the next, so the
                # runtime not knowing the id is expected rather than news. The
                # operation reports its own outcome; a status read that lands
                # in that gap must not pre-empt it. Marking it Error here made
                # a rebuild fail from the outside while it was still working,
                # and left the container Error after it had succeeded.
                return container
            # Gone from the runtime with nothing operating on it. Saying so
            # beats reporting the last state it was seen in, which reads as
            # running.
            container.status = consts.ERROR
            container.status_reason = _('Container is not found in runtime')
            return container

    def list(self, context):
        """Every container this driver manages on this host.

        Returned as (containers, sandboxes-with-no-record). The second is what
        the caller needs to notice a sandbox whose container row is gone --
        the shape a create interrupted halfway leaves behind.
        """
        db_containers = objects.Container.list_by_host(context, CONF.host)
        by_id = {c.container_id: c for c in db_containers if c.container_id}

        try:
            response = self.runtime_stub.ListContainers(
                api_pb2.ListContainersRequest())
        except grpc.RpcError as e:
            LOG.warning('Could not list containers: %s', e)
            return db_containers, []

        unrecorded = []
        for item in response.containers:
            recorded = by_id.get(item.id)
            if recorded is not None:
                self._populate_container_state(recorded, item)
            elif item.labels.get(self.OWNER_LABEL):
                unrecorded.append(item.id)
        return db_containers, unrecorded

    def get_websocket_url(self, context, container):
        """Where to attach to this container's main process.

        The runtime serves the stream itself, on this node's loopback -- which
        is why zun-wsproxy runs here. Attach rather than exec: this is the
        process the container was created to run, not a new one.
        """
        if not container.container_id:
            raise exception.ZunException(_(
                'Container %s was never created on this host') % container.uuid)
        response = self.runtime_stub.Attach(api_pb2.AttachRequest(
            container_id=container.container_id,
            tty=bool(container.tty or container.interactive),
            stdin=True,
            stdout=True,
            # A terminal merges the two, and asking for both is refused.
            stderr=not (container.tty or container.interactive),
        ))
        if not response.url:
            raise exception.ZunException(_(
                'the runtime returned no streaming url for attach'))
        mark = (gate_permit.mark_size(container.uuid)
                if container.tty else None)
        if mark:
            # The session of this address is sized from outside it, and
            # where there is a gate the proxy asks the gate for the size:
            # this is what lets it. Without it a terminal attached to
            # while it ran was never sized.
            return '%s#size=%s' % (response.url, mark)
        return response.url

    def get_logs_url(self, context, container, stdout=True, stderr=True):
        """Where to follow this container's output.

        Its log file, read by zun-wsproxy on this node from where it ends
        now. Not the runtime's Attach, which this used to answer with: that
        is there only while the container runs, so a client attaching
        before the start was refused, and it speaks in channels whose
        marks reached the client as output (see zun.websocket.log_follow).
        """
        if not container.container_id:
            raise exception.ZunException(
                _('Container %s was never created on this host')
                % container.uuid)
        path = logfiles.current(CONF.cri_log_root, container.uuid)
        offset = log_follow.size(path)
        return log_follow.url(
            container.uuid, offset, stdout=stdout, stderr=stderr,
            permit=gate_permit.mark_log(container.uuid, offset, stdout,
                                        stderr))

    def attach_stream_target(self, context, container, logs=False):
        """What zun-wsproxy attaches to a container by (1.67).

        Not a url: the runtime has one only while the container runs, and
        this is asked before the start as well (1.70). The proxy, on this
        node, joins the runtime's stream once there is one and reads the
        log until then, from its beginning when what was written so far
        is asked for and from where it ends now otherwise.
        """
        path = logfiles.current(CONF.cri_log_root, container.uuid)
        target = {'kind': 'cri-attach',
                  'uuid': container.uuid,
                  'tty': bool(container.tty),
                  'offset': 0 if logs else log_follow.size(path),
                  'size_key': container.uuid if container.tty else None}
        # What zun-stream-gate will do for this session, where the proxy
        # reaches the node through it: this container and no other.
        target['permit'] = gate_permit.seal({
            'uuid': container.uuid, 'may': list(gate_permit.DOINGS),
            'tty': target['tty'], 'offset': target['offset'],
            'size_key': target['size_key']})
        return target

    def pull_image(self, context, repo, tag, image_pull_policy='always',
                   driver_name=None, registry=None):
        """Fetch an image through the runtime, which is where it has to end up.

        Not delegated to zun's image drivers, which is what the docker driver
        does: the default one of those talks to a docker daemon, and there is
        none here -- an attempt reaches a socket that does not exist and fails
        as ENOENT, several layers from anything that names an image.

        The runtime's own image service is also what the capsule path has
        always used, so both shapes now pull the same way into the same store,
        which was the point of putting them on one runtime.

        image_loaded is True because there is nothing left to load: the image
        is in the runtime's store, not in a file waiting to be imported.
        """
        ref = utils.image_reference(repo, tag)
        try:
            self._pull_image_ref(ref)
        except grpc.RpcError as e:
            if e.code() == grpc.StatusCode.NOT_FOUND:
                raise exception.ImageNotFound(image=ref)
            raise exception.ZunException(
                _('could not pull %(ref)s: %(err)s')
                % {'ref': ref, 'err': e})
        return {'image': ref, 'path': None, 'driver': 'cri'}, True

    def search_image(self, context, repo, tag, driver_name, exact_match):
        # A container runtime has no registry search. Saying so beats
        # answering with an empty list, which reads as "no such image".
        raise exception.OperationNotSupported(message=_(
            'this runtime cannot search a registry; name the image exactly'))

    def capsule_stats(self, context, capsule):
        """Return per-container resource usage for one capsule.

        The runtime already accounts for this -- it is what a kubelet reads to
        answer "kubectl top" and what autoscaling on CPU or memory is driven
        from. Without it a capsule is a black box: its owner can see that the
        workload runs and nothing about what it uses, and a
        HorizontalPodAutoscaler has no signal at all.

        CPU arrives as a cumulative count of nanoseconds rather than a rate, so
        it is passed on exactly as the runtime gives it, with its timestamp.
        Turning two readings into a rate belongs to the caller: only the caller
        knows which earlier reading belongs to the same container, and a rate
        computed here would be wrong across a restart.
        """
        pod_id = capsule.container_id
        if not pod_id:
            return {'stats': [], 'network': None}

        response = self.runtime_stub.ListContainerStats(
            api_pb2.ListContainerStatsRequest(
                filter=api_pb2.ContainerStatsFilter(pod_sandbox_id=pod_id)))

        out = []
        for stats in response.stats:
            entry = {
                'container_id': stats.attributes.id,
                'name': stats.attributes.metadata.name,
            }
            if stats.HasField('cpu'):
                entry['timestamp'] = stats.cpu.timestamp
                if stats.cpu.HasField('usage_core_nano_seconds'):
                    entry['cpu_usage_core_nanoseconds'] = \
                        stats.cpu.usage_core_nano_seconds.value
            if stats.HasField('memory'):
                entry.setdefault('timestamp', stats.memory.timestamp)
                if stats.memory.HasField('working_set_bytes'):
                    entry['memory_working_set_bytes'] = \
                        stats.memory.working_set_bytes.value
                if stats.memory.HasField('usage_bytes'):
                    entry['memory_usage_bytes'] = \
                        stats.memory.usage_bytes.value
            out.append(entry)
        return {'stats': out, 'network': self._sandbox_network(pod_id)}

    def _sandbox_network(self, pod_id):
        """Bytes across the capsule's own network namespace.

        One figure for the capsule rather than one per container: the
        containers share a namespace, so there is one link and it belongs to
        the sandbox. ⚠️ Only PodSandboxStats carries it -- the container-level
        messages have no network field at all, which is why this read as
        unavailable for as long as it was fetched from there.

        None rather than zeros when it cannot be read: a zero is a claim that
        nothing crossed the link, and the caller has no way to tell that claim
        from silence.
        """
        try:
            resp = self.runtime_stub.PodSandboxStats(
                api_pb2.PodSandboxStatsRequest(pod_sandbox_id=pod_id))
        except grpc.RpcError as e:
            LOG.debug('No network figures for sandbox %(id)s: %(err)s',
                      {'id': pod_id, 'err': e})
            return None
        net = resp.stats.linux.network
        if not net.HasField('default_interface'):
            return None
        iface = net.default_interface
        return {
            'timestamp': net.timestamp,
            'name': iface.name,
            'rx_bytes': iface.rx_bytes.value,
            'rx_errors': iface.rx_errors.value,
            'tx_bytes': iface.tx_bytes.value,
            'tx_errors': iface.tx_errors.value,
        }

    def delete_capsule(self, context, capsule, force, grace=None):
        """Remove a capsule, with all it holds.

        grace: the seconds its containers are given to stop by themselves.
        None is as it always was: a sandbox is stopped with no time for
        what runs in it, and only one with sidecars is stopped in order.
        """
        pod_id = capsule.container_id
        if self.is_released(capsule):
            # release_finished took the sandbox and the ports already.
            pod_id = None
        try:
            if pod_id:
                if not force:
                    if grace is None:
                        self._stop_in_pod_order(capsule)
                    else:
                        self._stop_within(capsule, grace, context)
                self._delete_sandbox(context, capsule, pod_id)
                self._delete_neutron_ports(context, capsule)
            else:
                # Left by a create whose sandbox never came up, before
                # _undo_create released it.
                self._release_cgroup_of_no_sandbox(capsule)
                if not self.is_released(capsule):
                    # Or written off after a move, with its ports kept
                    # for it: nothing else gives those back. One whose
                    # create was undone has none on record.
                    self._delete_neutron_ports(context, capsule)
            self._release_shares(capsule)
        except Exception:
            with excutils.save_and_reraise_exception():
                # A forced delete removes the record even so, and with it the
                # only thing that could ever name these files again. Otherwise
                # the capsule stays, its logs stay readable, and the retry
                # gets here.
                if force:
                    self._remove_files_of(capsule)
        self._remove_files_of(capsule)

    def _remove_files_of(self, capsule):
        hostsfile.remove(CONF.cri_hosts_root, capsule.uuid)
        self._remove_member_logs(capsule)

    @staticmethod
    def _remove_member_logs(capsule):
        # After the sandbox: nothing is writing to them now. Read as
        # _sidecars_of reads its list, and for the same reason.
        try:
            members = (list(getattr(capsule, 'containers', None) or []) +
                       list(getattr(capsule, 'init_containers', None) or []))
        except Exception as e:
            LOG.warning('Could not list the containers of %(uuid)s, so their '
                        'logs stay: %(err)s',
                        {'uuid': capsule.uuid, 'err': e})
            return
        for member in members:
            logfiles.remove(CONF.cri_log_root, member.uuid)

    def _stop_in_pod_order(self, capsule):
        """Stop main containers first and sidecars last, in reverse order.

        A sidecar outlives what it serves. Only with sidecars: stopping the
        sandbox stops everything at once, which is enough without them.
        """
        sidecars = _sidecars_of(capsule)
        if not sidecars:
            return
        for member in list(capsule.containers or []) + sidecars[::-1]:
            if not member.container_id:
                continue
            try:
                self.runtime_stub.StopContainer(
                    api_pb2.StopContainerRequest(
                        container_id=member.container_id, timeout=10))
            except grpc.RpcError as e:
                # Removal is the goal, and the sandbox's stop follows anyway.
                LOG.debug("Container %(id)s did not stop in order: %(err)s",
                          {'id': member.container_id, 'err': e})

    #: What a container is left to stop in at the least, as by kubelet.
    LEAST_TIME_TO_STOP = 2

    def _stop_within(self, capsule, grace, context=None):
        """Ask the containers of a capsule to stop, and wait that long.

        ⚠️ The sandbox's own stop gives what runs in it no time at all:
        the runtime kills each container at once, a database as a power
        cut would. So each is stopped by itself first.

        The main containers at once, each with the whole of the time, and
        not one after the other with what the one before left; then the
        sidecars, the last started first, with what is left of it. A
        sidecar outlives what it serves. None is left less than
        LEAST_TIME_TO_STOP, the time being up or not.

        What a container asked to be done before it is stopped (preStop)
        is done first, in its time. A sidecar's begins with the others',
        as kubelet's does, and only its stop waits for its turn. With no
        time at all none is run.

        Nothing that fails here keeps the capsule: its removal is the
        goal, and the sandbox's stop follows.
        """
        stop = {'deadline': time.monotonic() + grace,
                'hurried': threading.Event(), 'going': set(),
                'hooks': grace > 0, 'context': context}
        self._stopping[capsule.uuid] = stop
        try:
            sidecars = [m for m in _sidecars_of(capsule) if _runs(m)]
            ahead = {}
            for member in sidecars:
                if stop['hooks'] and _hook_of(member, 'preStop'):
                    ahead[member.uuid] = threading.Thread(
                        target=self._run_pre_stop, args=(stop, member),
                        daemon=True)
                    ahead[member.uuid].start()
            # An init container that still runs, in a capsule deleted
            # while it is made, is one of those stopped first.
            self._stop_at_once(stop, [
                m for m in (list(capsule.init_containers or []) +
                            list(capsule.containers or []))
                if _runs(m) and m not in sidecars])
            for member in sidecars[::-1]:
                if member.uuid in ahead:
                    ahead[member.uuid].join(
                        max(0, stop['deadline'] - time.monotonic()))
                self._stop_at_once(stop, [member], hooks=False)
        except Exception as e:
            LOG.warning('The containers of capsule %(uuid)s were not all '
                        'asked to stop before its sandbox was: %(err)s',
                        {'uuid': capsule.uuid, 'err': e})
        finally:
            self._stopping.pop(capsule.uuid, None)

    def _time_left(self, stop):
        left = int(math.ceil(stop['deadline'] - time.monotonic()))
        return max(left, self.LEAST_TIME_TO_STOP)

    def _run_pre_stop(self, stop, member):
        self._run_hook(stop['context'], member, 'preStop',
                       stop['deadline'] - time.monotonic(),
                       until=lambda: stop['deadline'])

    def _stop_at_once(self, stop, members, hooks=True):
        """Stop these together, and again with less time when hurried."""
        if not members:
            return
        # Worked out once, for all of them: each has the same.
        timeout = self._time_left(stop)
        done = threading.Event()
        going = stop['going']
        going.update(m.container_id for m in members)

        def one(member):
            try:
                mine = timeout
                if (hooks and stop['hooks'] and
                        _hook_of(member, 'preStop')):
                    self._run_pre_stop(stop, member)
                    mine = self._time_left(stop)
                self._ask_to_stop(member.container_id, mine)
            finally:
                going.discard(member.container_id)
                if not going.intersection(
                        m.container_id for m in members):
                    done.set()

        for member in members:
            thread = threading.Thread(target=one, args=(member,),
                                      daemon=True)
            thread.start()
        while not done.is_set():
            if stop['hurried'].wait(0.2):
                stop['hurried'].clear()
                sooner = self._time_left(stop)
                for container_id in list(going):
                    # Beside the stop that is waiting, or the hook that is
                    # running: the runtime kills at the earlier of the two,
                    # and all end with it.
                    threading.Thread(
                        target=self._ask_to_stop,
                        args=(container_id, sooner), daemon=True).start()

    def _run_hook(self, context, member, which, seconds, until=None):
        """Do what a container asked to be done; True when it was.

        A command in the container, or a wait. Never raises and never
        takes longer than it is given: a hook that fails keeps nothing
        back, and is counted on the member's record with the time and, in
        one word, why. ⚠️ Not with what it printed: a hook's output is the
        tenant's own, a password as likely as not, and kubelet keeps it
        out of its events for that.
        """
        hook = _hook_of(member, which) or {}
        why = None
        try:
            if 'sleep' in hook:
                self._wait_out(
                    min((hook['sleep'] or {}).get('seconds') or 0, seconds),
                    until)
            else:
                command = (hook.get('exec') or {}).get('command')
                if not command:
                    why = 'could-not-run'
                else:
                    code, _out, _err = self._exec_in_container(
                        member.container_id, list(command),
                        max(1, int(math.ceil(seconds))))
                    if code != 0:
                        why = 'exited'
        except exception.Invalid:
            why = 'timeout'
        except Exception as e:
            timed_out = (isinstance(e, grpc.RpcError) and
                         callable(getattr(e, 'code', None)) and
                         e.code() == grpc.StatusCode.DEADLINE_EXCEEDED)
            why = 'timeout' if timed_out else 'could-not-run'
            LOG.debug('The %(which)s of container %(id)s: %(err)s',
                      {'which': which, 'id': member.container_id, 'err': e})
        if why is None:
            return True
        LOG.info('The %(which)s of container %(uuid)s failed: %(why)s',
                 {'which': which, 'uuid': member.uuid, 'why': why})
        try:
            name = HOOK_RECORDS[which]
            record = (member.healthcheck or {}).get('k8s_lifecycle') or {}
            _note_lifecycle(member, **{
                name + '_failures': int(
                    record.get(name + '_failures') or 0) + 1,
                name + '_failed_at': time.time(),
                name + '_failure': why})
            self._save_lifecycle(context, member)
        except Exception as e:
            LOG.debug('Could not write down the failed %(which)s of '
                      '%(uuid)s: %(err)s',
                      {'which': which, 'uuid': member.uuid, 'err': e})
        return False

    @staticmethod
    def _wait_out(seconds, until=None):
        """Wait, in short steps, and no longer than until() allows."""
        end = time.monotonic() + seconds
        while True:
            left = min(end, until()) if until else end
            left -= time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 0.2))

    def _before_it_is_stopped(self, context, member, grace):
        """Run the preStop of one container; the seconds it has left.

        For a container stopped by itself, for a probe that failed: its
        hook's time is taken from what it is given, of which at least
        LEAST_TIME_TO_STOP is left.
        """
        if not _hook_of(member, 'preStop'):
            return grace
        started = time.monotonic()
        self._run_hook(context, member, 'preStop', grace)
        left = int(math.ceil(grace - (time.monotonic() - started)))
        return max(left, self.LEAST_TIME_TO_STOP)

    def _ask_to_stop(self, container_id, timeout):
        try:
            self.runtime_stub.StopContainer(api_pb2.StopContainerRequest(
                container_id=container_id, timeout=timeout))
        except Exception as e:
            # Gone already, as often as not.
            LOG.debug("Container %(id)s did not stop in its time: %(err)s",
                      {'id': container_id, 'err': e})

    def hurry_stop(self, capsule_uuid, grace):
        """Give a capsule that is being stopped less time than it has.

        Its delete was asked again, with a shorter time. Never more: what
        was promised to whoever asked first is kept. Held in memory and
        called from the RPC handler, as abandon_create is, since the
        second delete queues behind the first for the capsule's lock.
        """
        asked = self._asked.get(capsule_uuid)
        # Kept for a create this delete gives up: see
        # _stop_what_runs_of_abandoned.
        self._asked[capsule_uuid] = grace if asked is None else min(asked,
                                                                    grace)
        stop = self._stopping.get(capsule_uuid)
        if stop is None:
            return
        deadline = time.monotonic() + grace
        if deadline < stop['deadline']:
            stop['deadline'] = deadline
            stop['hurried'].set()

    def _delete_sandbox(self, context, owner, pod_id):
        """Stop and remove a sandbox, whether it held one container or many.

        A sandbox that is already gone is not an error: this runs on the delete
        path, and the caller's goal is that it not be there.

        ⚠️ Stopping and removing are attempted separately, because removal is
        the goal and stopping is only the courteous way to reach it. Held in
        one try, a stop that hangs takes the removal with it -- and a stop
        hangs whenever the shim is gone, since the runtime waits for a task
        nothing will answer for. The capsule then cannot be deleted, at all,
        ever: every retry waits for the same absent shim, the record stays,
        and the resources stay accounted for with nothing visibly holding
        them. Measured on 42 capsules that had been undeletable for five days.

        Removing a sandbox that could not be stopped is what the CRI asks for
        anyway -- RemovePodSandbox is specified to force-terminate whatever is
        still running inside.
        """
        attempts = 1
        try:
            response = self.runtime_stub.StopPodSandbox(
                api_pb2.StopPodSandboxRequest(pod_sandbox_id=pod_id))
            LOG.debug("podsandbox is stopped: %s", response)
        except exception.CommandError as e:
            if 'error occurred when try to find sandbox' in str(e):
                LOG.debug("cannot find pod sandbox %s in runtime", pod_id)
            else:
                raise
        except grpc.RpcError as e:
            if e.code() == grpc.StatusCode.NOT_FOUND:
                LOG.debug("podsandbox %s was already gone", pod_id)
            elif e.code() in (grpc.StatusCode.DEADLINE_EXCEEDED,
                              grpc.StatusCode.UNAVAILABLE):
                LOG.warning("Could not stop podsandbox %(id)s (%(code)s); "
                            "removing it anyway, since waiting again would "
                            "wait for the same thing: %(err)s",
                            {'id': pod_id, 'code': e.code(), 'err': e})
                if self._kill_vm(pod_id):
                    attempts = self.REMOVE_ATTEMPTS
            else:
                raise

        while True:
            # The runtime takes a moment to see that the VM is gone, and
            # fails the calls that were on their way to it.
            attempts -= 1
            try:
                self._remove_sandbox(pod_id)
                break
            except Exception as e:
                if attempts <= 0:
                    raise
                LOG.info('Removing podsandbox %(id)s again: %(err)s',
                         {'id': pod_id, 'err': e})
                time.sleep(self.REMOVE_INTERVAL)

        self._release_pod_cgroup(owner)

    def _release_pod_cgroup(self, owner):
        """Remove the directory, or slice, the sandbox of `owner` ran under.

        The pod cgroup is ours when _apply_pod_ceiling made it before the
        runtime did; the runtime removes only what it created, so the
        directory would outlive the capsule one empty dir at a time. Gone
        already, or still holding the runtime's children, are both fine.

        ⚠️ Also when the sandbox never came up: the directory exists before
        RunPodSandbox is called, and a sandbox with no id is never removed,
        so nothing else reaches it. Measured on the testbed: 24 empty
        directories under zun.slice on one node, each a capsule whose
        sandbox failed to start.
        """
        if self._systemd_cgroups(self._runtime_of(owner)):
            self._release_slice(owner)
            return
        try:
            os.rmdir(self.CGROUP_ROOT + self._sandbox_cgroup_parent(owner))
        except OSError:
            pass

    # After the VM was killed; see _delete_sandbox.
    REMOVE_ATTEMPTS = 5
    REMOVE_INTERVAL = 2

    def _remove_sandbox(self, pod_id):
        try:
            response = self.runtime_stub.RemovePodSandbox(
                api_pb2.RemovePodSandboxRequest(pod_sandbox_id=pod_id))
            LOG.debug("podsandbox is removed: %s", response)
        except exception.CommandError as e:
            if 'error occurred when try to find sandbox' in str(e):
                LOG.debug("pod sandbox %s was already gone", pod_id)
            else:
                raise
        except grpc.RpcError as e:
            if e.code() != grpc.StatusCode.NOT_FOUND:
                raise
            LOG.debug("podsandbox %s was already gone", pod_id)
        self.__dict__.get('_sandboxes_stopped', set()).discard(pod_id)

    @staticmethod
    def _kill_vm(pod_id, proc='/proc'):
        """End the VM of a sandbox that cannot be stopped from within.

        Stopping relies on the guest: its kernel has to end the processes of
        the pod, and one that holds a lock on an export whose server is gone
        does not end. Removing the sandbox waits for the very same thing.
        What the guest is, and whether it wants to go, is the tenant's doing;
        that it goes is not to depend on either.

        The sandbox id is in the name the runtime gives the VM. Only a whole
        argument of a QEMU process counts. Returns whether there was one.
        """
        found = False
        name = ('sandbox-%s' % pod_id).encode()
        for entry in os.listdir(proc):
            if not entry.isdigit():
                continue
            try:
                exe = os.path.basename(
                    os.readlink(os.path.join(proc, entry, 'exe')))
                if not exe.startswith('qemu-system-'):
                    continue
                with open(os.path.join(proc, entry, 'cmdline'), 'rb') as f:
                    if name not in f.read().split(b'\0'):
                        continue
                LOG.warning('Killing the VM of podsandbox %(id)s, process '
                            '%(pid)s', {'id': pod_id, 'pid': entry})
                os.kill(int(entry), signal.SIGKILL)
                found = True
            except OSError as e:
                LOG.debug('Skipped process %(pid)s: %(err)s',
                          {'pid': entry, 'err': e})
        return found

    def _remove_container(self, container_id):
        """Remove one container, quietly when it is already gone."""
        try:
            self.runtime_stub.RemoveContainer(
                api_pb2.RemoveContainerRequest(container_id=container_id))
        except grpc.RpcError as e:
            if e.code() != grpc.StatusCode.NOT_FOUND:
                raise

    def _delete_neutron_ports(self, context, capsule):
        if not capsule.addresses:
            return

        neutron_ports = set()
        all_ports = set()
        for net_uuid, addrs_list in capsule.addresses.items():
            for addr in addrs_list:
                all_ports.add(addr['port'])
                if not addr['preserve_on_delete']:
                    port_id = addr['port']
                    neutron_ports.add(port_id)

        neutron_api = neutron.NeutronAPI(context)
        neutron_api.delete_or_unbind_ports(all_ports, neutron_ports)
