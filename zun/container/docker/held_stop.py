#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
#    implied. See the License for the specific language governing
#    permissions and limitations under the License.

"""Ending a container that holds a passed-through block volume.

Such a container runs in a VM, and the volume is a disk of that VM. What
the container wrote and the guest has not yet written to the disk lives
in the guest's page cache; it is written when the guest lets go of the
container (unmounts the volume), and the runtime reports the container
ended only after that (Kata fivetime-4.4.0-492d199 and later, which wait
up to 600 seconds; from 698e50e the shim also answers signals for a
container whose process has ended while that goes on, instead of asking
a guest agent busy with it). Anything that ends the VM first loses that
data.

dockerd does. A SIGKILL sent through dockerd -- `docker kill`, and the
kill that ends `docker stop`, `docker restart` and `docker rm -f` once
their grace runs out -- is followed ten seconds later, if the container
has not reported its end, by a SIGKILL dockerd sends straight to the
task's process, which for a VM runtime is the VMM (moby daemon/kill.go,
Kill). Measured with 50 MiB unwritten on a volume held to 0.5 MB/s:
`docker rm -f` ended the VM after 10.6 s, `docker stop -t 300` (with an
older runtime) after 36 s, and the file was gone both times.

So these containers are ended in three steps that dockerd cannot cut
short:

1. The stop signal goes through dockerd, as `docker kill -s <signal>`.
   For any signal but SIGKILL that only signals, and returns. What keeps
   the restart policy from bringing the container back is that dockerd
   cancels its restart manager -- and it does that only for the
   container's own stop signal, or for any signal when the container has
   none (moby daemon/kill.go, killWithSignal; ShouldRestart restarts an
   `always` container whatever else it was marked with). So the cancel is
   made with the signal that makes it: the container's StopSignal if it
   has one, SIGCONT otherwise, which no process can block or be ended by.
   A paused container is unpaused first: a frozen process ends on no
   signal, and dockerd thaws it for the stop signal only.
2. If the process is still running when the grace runs out, SIGKILL goes
   to it through containerd, not dockerd: same effect inside the guest,
   and nothing follows it. A kill the runtime does not answer is no
   reason to stop waiting: the process may have ended already.
3. The container is waited for until dockerd sees it ended, for as long
   as [docker] passthrough_release_timeout; only past that is it killed
   through dockerd, as before.

A step that finds the container already ended -- it ended between two
calls -- ends the stop there, as a success.

Every step but the wait is one short call, and the wait sleeps between
looks, so a container taking minutes to let go holds only its own
request -- not a worker the node's other containers need.
"""

import time

from oslo_log import log as logging

import zun.conf

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

SIGKILL = 9
# Signals by which a caller asks for the process to be killed outright.
KILL_NAMES = frozenset(['9', 'KILL', 'SIGKILL'])
# How often an ending container is looked at.
POLL_INTERVAL = 2
# Grace when none is given: dockerd's own default for `docker stop`.
DEFAULT_GRACE = 10


def is_kill(signal):
    """Whether `signal` asks for the process to be killed outright."""
    return signal is None or str(signal).upper() in KILL_NAMES | {'NONE'}


_TASKS = {}


def _task_stub():
    # Imported here: the CRI driver module also makes gRPC safe to call
    # from eventlet's native threads (see _grpc_on_native_threads there),
    # which this stub relies on just as the CRI driver's own do.
    import grpc

    from zun.container.cri import driver as cri_driver
    from zun.criapi import tasks_pb2_grpc

    address = (CONF.docker.containerd_address or
               CONF.cri_containerd_address)
    if address not in _TASKS:
        _TASKS[address] = cri_driver._off_hub(
            tasks_pb2_grpc.TasksStub(grpc.insecure_channel(address)))
    return _TASKS[address]


def _state(docker, container_id):
    from docker import errors
    try:
        return docker.inspect_container(container_id).get('State') or {}
    except errors.NotFound:
        return {}


def _running(docker, container_id):
    return bool(_state(docker, container_id).get('Running'))


def _wait_gone(docker, container_id, seconds, clock, sleep):
    deadline = clock() + seconds
    while _running(docker, container_id):
        if clock() >= deadline:
            return False
        sleep(POLL_INTERVAL)
    return True


def _kill_through_containerd(container_id):
    from zun.criapi import tasks_pb2
    _task_stub().Kill(
        tasks_pb2.KillRequest(container_id=container_id, signal=SIGKILL,
                              all=True),
        metadata=(('containerd-namespace',
                   CONF.docker.containerd_namespace),),
        timeout=30)


def end(docker, container_id, grace=None, signal=None,
        clock=time.monotonic, sleep=time.sleep):
    """End a container without letting dockerd kill its VM early.

    `grace` is how long the process has to end on `signal` before it is
    killed; a signal that asks for a kill (see is_kill) skips that.
    Returns once the container is no longer running. Raises what dockerd
    raises for a container that is not there or not running.
    """
    state = _state(docker, container_id)
    if not state.get('Running'):
        return
    if state.get('Paused'):
        # A frozen process ends on no signal, SIGKILL included, and dockerd
        # thaws it only for the container's own stop signal (or any signal
        # when the image names none). Without this, a paused container of
        # an image with a StopSignal waited out the whole release timeout
        # and then went through dockerd's kill all the same.
        docker.unpause(container_id)
    outright = signal is not None and is_kill(signal)
    own = _own_stop_signal(docker, container_id)
    # The cancel alone when the kill is outright: the kill itself must
    # not go through dockerd.
    cancel = own or 'SIGCONT'
    first = cancel if outright else (signal or own or 'SIGTERM')
    if not _signal(docker, container_id, first):
        return
    cancelled = not own or _signum(first) == _signum(own)
    if not outright:
        grace = DEFAULT_GRACE if grace is None else int(grace)
        if _wait_gone(docker, container_id, grace, clock, sleep):
            return

    if not cancelled:
        # A signal of the caller's choosing that is not the container's
        # own: dockerd's `stop --signal` would not have cancelled the
        # restart either, but the kill that ends its grace would.
        try:
            if not _signal(docker, container_id, cancel):
                return
        except Exception as e:
            # The process may have ended on the first signal already, and
            # a runtime still writing the volume back may not answer for
            # it; the kill and the wait below are what matter.
            LOG.warning('Could not send %(sig)s to container %(id)s: '
                        '%(err)s', {'sig': cancel, 'id': container_id,
                                    'err': e})
    try:
        _kill_through_containerd(container_id)
    except Exception as e:
        # Ended just as the grace ran out: containerd no longer knows the
        # task, and there is nothing left to kill.
        if not _running(docker, container_id):
            return
        # Not dockerd's kill yet: the process may well have ended already,
        # with the runtime still writing the volume back and not answering
        # for the container meanwhile (Kata 492d199 forwarded the signal to
        # a guest agent busy with exactly that, and the call timed out).
        # Killing through dockerd now would end that write-back. The wait
        # below ends it the same way, only later, if nothing comes of it.
        LOG.warning('Could not kill container %(id)s through containerd; '
                    'waiting for it to end all the same: %(err)s',
                    {'id': container_id, 'err': e})

    release = CONF.docker.passthrough_release_timeout
    if _wait_gone(docker, container_id, release, clock, sleep):
        return
    LOG.error('Container %(id)s was killed and still runs after '
              '%(secs)s seconds; it is killed through dockerd, which ends '
              'its VM, and what the guest had not written to its volume '
              'is lost.', {'id': container_id, 'secs': release})
    _kill_through_dockerd(docker, container_id, clock, sleep)


def _signal(docker, container_id, signal):
    """Signal through dockerd; False if the container had already ended.

    dockerd refuses to signal a container that is not running, and one
    that ended between the look and the signal is what was wanted.
    """
    try:
        docker.kill(container_id, signal)
    except Exception:
        if not _running(docker, container_id):
            return False
        raise
    return True


# dockerd's kill waits ten seconds, kills the task's process, and waits two
# more; a little over that, so that what follows -- a start, a remove --
# finds the container ended.
DOCKERD_KILL_WAIT = 15


def _kill_through_dockerd(docker, container_id, clock, sleep):
    if _signal(docker, container_id, None):
        _wait_gone(docker, container_id, DOCKERD_KILL_WAIT, clock, sleep)


def _own_stop_signal(docker, container_id):
    """The container's StopSignal (its image's, or set at create).

    None if it has none, and then `docker stop` sends SIGTERM.
    """
    try:
        config = docker.inspect_container(container_id).get('Config') or {}
    except Exception:
        config = {}
    return config.get('StopSignal') or None


def _signum(name):
    """A signal as dockerd parses it.

    A number, or a name with or without SIG, in any case.
    """
    import signal as signals
    text = str(name).strip().upper()
    if text.isdigit():
        return int(text)
    if not text.startswith('SIG'):
        text = 'SIG' + text
    value = getattr(signals, text, None)
    return int(value) if value is not None else text
