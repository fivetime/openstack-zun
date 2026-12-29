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

"""A streamed exec (API 1.59), as zun-wsproxy serves it.

The client speaks the channel protocol (see channel) whatever the runtime
is. Two runtimes, two ways in:

* The CRI runtime's streaming server already speaks it. The proxy dials the
  url the runtime made, offering v5 first, and passes frames through; the
  runtime ends the command itself when the connection does (a containerd
  that does not, kills nothing -- the fork's does).
* A docker daemon speaks its own: exec start is an HTTP upgrade carrying
  stdout and stderr in 8-byte-headed frames, and stdin raw the other way.
  The proxy starts the exec and translates. Docker ends nothing when its
  connection does, so the proxy has the node kill it (container_exec_kill).

Nothing is buffered beyond what is in flight: output is read from the
runtime only while what the client has not taken is under
[websocket_proxy] stream_buffer_limit, so a slow reader slows the command
instead of growing this process.
"""

import collections
import errno
import os
import queue
import re
import select
import socket
import ssl
import struct
import threading
import time

from oslo_log import log as logging
from oslo_serialization import jsonutils
import websocket

from zun.common import context as zun_context
from zun.common import exception
from zun.common import refusals
from zun.compute import rpcapi
import zun.conf
from zun.container.docker import utils as docker_utils
from zun.criapi import api_pb2
from zun.websocket import channel
from zun.websocket import node
from zun.websocket import sizes

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

# How long to wait for the daemon to say a finished exec is finished: the
# stream ends a moment before the exec's state does.
EXIT_CODE_WAIT = 5
# How long a command asked to be killed at its deadline may take to end
# before its client is told anyway.
KILL_GRACE = 10
# How long a client that has stopped reading is waited for, at the end,
# to take what is still queued for it.
DRAIN_TIMEOUT = 30
# Frames of stdin waiting for a runtime that is not reading them yet.
STDIN_QUEUE = 64


class StreamBroken(Exception):
    """The runtime's connection failed mid-stream."""


class StreamRefused(Exception):
    """The exec cannot be reached; said to the client before the upgrade.

    `reason` is what the client reads, and never names an address: the
    runtime's is in the token precisely so that callers do not see it.
    """

    def __init__(self, code, reason):
        super(StreamRefused, self).__init__(reason)
        self.code = code
        self.reason = reason


def open_stream(payload):
    """The stream a token's payload names, ready for its client."""
    target = payload['target']
    kind = target.get('kind')
    if kind == 'cri':
        stream = CriExecStream(payload)
    elif kind == 'docker':
        stream = DockerExecStream(payload)
    elif kind == 'docker-attach':
        stream = DockerAttachStream(payload)
    elif kind == 'cri-attach':
        stream = CriAttachStream(payload)
    else:
        raise StreamRefused(400, 'unknown exec target')
    stream.connect()
    return stream


def _not_started(why):
    """docker's words for an exec that never began."""
    return ('OCI runtime exec failed: exec failed: unable to start '
            'container process: %s\r\n' % why).encode()


class ExecStream(object):
    """What both ways in share: the deadline, the end, the client side."""

    # What the runtime lets the client do: v5 when stdin can be closed.
    protocol = channel.V5

    def __init__(self, payload):
        self.payload = payload
        self.target = payload['target']
        self.stdin = payload.get('stdin', False)
        self.timeout = payload.get('timeout')
        self.timed_out = False
        self._watchdog = None

    # The deadline is kept by its own thread because the main loop can be
    # held up in a send to a client that stopped reading; what it does is
    # end the command, and the main loop then finds the stream ended.
    def _start_deadline(self):
        if not self.timeout:
            return
        self._watchdog = threading.Timer(self.timeout, self._expire)
        self._watchdog.daemon = True
        self._watchdog.start()

    def _expire(self):
        self.expired_at = time.time()
        self.timed_out = True
        LOG.info('Streamed exec ran past its %ss timeout, ending it',
                 self.timeout)
        self.end_command()

    def _stop_deadline(self):
        if self._watchdog:
            self._watchdog.cancel()

    def run(self, handler):
        self.handler = handler
        self._last_sent = time.time()
        self._start_deadline()
        try:
            self.relay()
            self._drain()
        finally:
            self._stop_deadline()
            self.close()

    def _drain(self):
        """Send the client what is still queued for it, the end included.

        The client's socket does not block: what it has not taken waits in
        websockify's queue, and the connection ending first loses it --
        output from the middle, and the Status that says how it ended.
        """
        deadline = time.time() + DRAIN_TIMEOUT
        while self.handler.send_parts:
            left = deadline - time.time()
            if left <= 0:
                LOG.info('Gave up on a streamed exec client that stopped '
                         'reading its last %d bytes', self._pending(
                             self.handler))
                return
            select.select([], [self.handler.request], [], min(left, 1))
            self.handler.send_frames()

    @staticmethod
    def _pending(handler):
        return sum(len(p) for p in handler.send_parts)

    def _to_client(self, frames):
        self._last_sent = time.time()
        self.handler.send_frames(frames)

    def _keep_alive(self):
        """Ping a client that has been sent nothing for a heartbeat.

        A command can be silent for longer than whatever stands between the
        proxy and its client lets a stream idle -- Envoy's default is five
        minutes -- and a stream cut there loses the output that comes after
        and the Status. Any frame resets such a timer; a ping is the one
        every websocket client answers and none passes on as output.
        """
        interval = CONF.websocket_proxy.heartbeat
        if (not interval or self.handler.send_parts or
                time.time() - self._last_sent < interval):
            return
        # Only into a socket with room for it: a ping cut short would leave
        # websockify a partial frame to finish before any other.
        if not select.select([], [self.handler.request], [], 0)[1]:
            return
        try:
            self.handler.send_ping()
        except ssl.SSLWantWriteError:
            return
        self._last_sent = time.time()

    def _end_with(self, status):
        self._to_client([status])

    def end_command(self):
        raise NotImplementedError()

    def connect(self):
        raise NotImplementedError()

    def relay(self):
        raise NotImplementedError()

    def close(self):
        raise NotImplementedError()


class CriExecStream(ExecStream):
    """The runtime's own stream, passed through frame for frame."""

    def __init__(self, payload):
        super(CriExecStream, self).__init__(payload)
        self._stdin = queue.Queue(STDIN_QUEUE)
        self._writer = None
        # What the client sent and the runtime has not taken yet.
        self._waiting = collections.deque()
        # A pair of sockets the writer says "taken" through.
        self._room = None
        # The key the terminal's size is left under, and the last sent.
        self._size_key = self.target.get('size_key')
        self._size_sent = None

    def connect(self):
        url = self.target['url']
        if url.startswith('https'):
            url = 'wss' + url[len('https'):]
        elif url.startswith('http'):
            url = 'ws' + url[len('http'):]
        try:
            self.backend = websocket.create_connection(
                url, subprotocols=list(channel.PROTOCOLS),
                skip_utf8_validation=True, enable_multithread=True)
        except websocket.WebSocketBadStatusException as e:
            # Used, expired, or never made: the runtime's urls are single
            # use and short lived.
            LOG.info('The runtime refused a streamed exec: %s', e)
            raise StreamRefused(502, 'the container runtime refused this '
                                     'exec; it may have been used already')
        except (OSError, websocket.WebSocketException) as e:
            LOG.warning('Could not reach the runtime for a streamed exec: '
                        '%s', e)
            raise StreamRefused(502, 'the container runtime could not be '
                                     'reached')
        # A runtime that predates v5 answers v4, or nothing at all, which is
        # v4 too: the subprotocol it serves exec on before any had a name.
        self.protocol = self.backend.subprotocol or channel.V4

    def end_command(self):
        # The runtime ends the command when its stream ends.
        try:
            if self.backend is not None:
                self.backend.abort()
        except OSError:
            pass

    def _write_stdin(self):
        while True:
            message = self._stdin.get()
            self._say_there_is_room()
            if message is None:
                return
            try:
                self.backend.send_binary(message)
            except (OSError, websocket.WebSocketException):
                return

    def _say_there_is_room(self):
        # Sockets and not a pipe, and taken hold of before use: a number
        # closed meanwhile could be another session's by the time it is
        # written to, a closed socket only refuses.
        room = self._room
        if room:
            try:
                room[1].send(b'.')
            except OSError:
                # Full, which says the same; or closed, and nobody waits.
                pass

    def _sized(self):
        """Pass on the terminal's size when it was set from outside.

        The client's own resize frames go through as they are; this is
        for the clients that set the size with a call of its own, which
        reaches zun-compute and is left for this session: see sizes.
        """
        if not self._size_key:
            return
        now = self._size_left()
        if now and now != self._size_sent:
            self._size_sent = now
            self._waiting.append(sizes.frame(*now))

    #: The node, once it has been reached for this session; False when it
    #: could not be, which is not tried again.
    _there = None

    def _size_left(self):
        if self._there is None:
            try:
                self._there = node.reach(permit=self.target.get('permit'),
                                         size_key=self._size_key)
            except node.Unreachable as e:
                LOG.warning('The size of a terminal cannot be read: %s', e)
                self._there = False
        return self._there.size() if self._there else None

    def _hand_on(self):
        """Give the runtime's writer what waits for it, as far as it takes.

        ⚠️ Never waits. A command that has ended does not read its input,
        and neither does the runtime for it: waited for here, what the
        runtime says of how the command ended would be read by nobody, and
        the client would wait for good. That was the case with every
        command that left more input behind than the queue holds.
        """
        # Asked first: under eventlet even put_nowait gives way to the hub
        # when the queue is full. This is the only one that puts, so room
        # seen is room had.
        while self._waiting and not self._stdin.full():
            self._stdin.put_nowait(self._waiting.popleft())

    def relay(self):
        # Written from a thread of its own: a command that does not read
        # its stdin must not stop its output from being read.
        self._room = socket.socketpair()
        for end in self._room:
            end.setblocking(False)
        self._writer = threading.Thread(target=self._write_stdin,
                                        daemon=True)
        self._writer.start()
        backend = self.backend.sock
        status_seen = False
        while True:
            self._sized()
            self._hand_on()
            rlist = []
            if self._waiting:
                # The client is not read while the runtime is behind: it
                # is the client that has to wait, not this process to
                # grow. The writer says when it has taken something.
                rlist.append(self._room[0])
            else:
                rlist.append(self.handler.request)
            if self._pending(self.handler) < CONF.websocket_proxy.\
                    stream_buffer_limit:
                rlist.append(backend)
            wlist = [self.handler.request] if self.handler.send_parts else []
            try:
                ins, outs, _x = select.select(rlist, wlist, [], 1)
            except (OSError, ValueError):
                # The deadline closed the runtime's socket under us.
                ins, outs = [], []
                if not self.timed_out:
                    raise
            if outs:
                self.handler.send_frames()
            self._keep_alive()
            if self.timed_out:
                self._end_with(channel.timeout(self.timeout))
                return
            if self._room[0] in ins:
                try:
                    self._room[0].recv(4096)
                except OSError:
                    pass
            self._hand_on()
            if self.handler.request in ins:
                messages, closed = self.handler.recv_frames()
                for message in messages:
                    if not self._from_client(message):
                        return
                if closed:
                    LOG.debug('Client left a streamed exec')
                    self.end_command()
                    return
            if backend in ins:
                try:
                    opcode, data = self.backend.recv_data()
                except (OSError, websocket.WebSocketException):
                    opcode, data = websocket.ABNF.OPCODE_CLOSE, b''
                if opcode == websocket.ABNF.OPCODE_CLOSE:
                    if self.timed_out:
                        self._end_with(channel.timeout(self.timeout))
                    elif not status_seen:
                        self._ended_unsaid()
                    return
                if isinstance(data, str):
                    data = data.encode()
                if channel.is_status(data):
                    status_seen = True
                self._to_client(self._in_words(data))

    def _in_words(self, message):
        """The message, or docker's words for a program that was not run.

        The runtime ends such an exec with an error of its own, which
        names no exit code; docker writes why and ends it with 126 or 127.
        """
        if not (self.target.get('docker_words')
                and channel.is_status(message)):
            return [message]
        try:
            said = jsonutils.loads(message[1:])
            refused = (said.get('reason') == 'InternalError'
                       and refusals.program(said.get('message')))
        except (ValueError, TypeError, AttributeError):
            return [message]
        if not refused:
            return [message]
        code, why = refused
        LOG.info('A streamed exec could not be started: %s', why)
        return [channel.frame(channel.STDERR, _not_started(why)),
                channel.exit_code(code)]

    def _ended_unsaid(self):
        self._end_with(channel.failure(
            'the container runtime ended the stream '
            'without saying how the command ended'))

    def _from_client(self, message):
        if not message:
            return True
        if message[0] == channel.CLOSE and self.target.get('tty'):
            # Kept here: with the input of a terminal the runtime lets go
            # of its output, and what is printed after that is lost.
            # containerd does it for an attach, and did for an exec until
            # 6faaa4a7d.
            return True
        if message[0] == channel.CLOSE and self.protocol != channel.V5:
            # The runtime has no way to be told; passed on it is ignored,
            # and the command waits for an end of input that never comes.
            self._end_with(channel.failure(
                'this node\'s container runtime cannot close stdin '
                '(it speaks %s)' % self.protocol, reason='BadRequest'))
            return False
        if message[0] in (channel.STDIN, channel.CLOSE) and not self.stdin:
            return True
        # In order, and without waiting: see _hand_on.
        self._waiting.append(message)
        self._hand_on()
        return True

    def close(self):
        if self._there:
            self._there.close()
        # A writer the queue has no room to tell ends when the runtime's
        # socket is closed under it, below.
        if self._writer and not self._stdin.full():
            self._stdin.put_nowait(None)
        try:
            if self.backend is not None:
                self.backend.close(timeout=1)
        except Exception:
            pass
        room, self._room = self._room, None
        for end in room or ():
            try:
                end.close()
            except OSError:
                pass


class CriAttachStream(CriExecStream):
    """A CRI container's own process, attached to before or while it runs.

    The runtime has a stream for it only while the container runs, and
    docker's clients attach first and start next: `run -i`, `run -it`,
    `start -ai`. So the session is taken at once and the runtime's stream
    joined as soon as there is one. What the container writes before that
    is read from its log (see zun.websocket.log_follow), and what the
    client sends before that is kept for it.

    ⚠️ A line the container has not ended is not in the log yet, so a
    shell's first prompt can be missing; everything of a command that was
    over before the stream could be joined is there.
    """

    NO_CODE = ('the session ended and the container did not: it can be '
               'attached to again')
    #: Seconds between looks at whether the container runs yet.
    LOOK_INTERVAL = 0.3
    #: Seconds a container attached to before its start is waited for.
    START_WAIT = 300

    def connect(self):
        self.backend = None
        self.uuid = self.target['uuid']
        try:
            self._there = node.reach(
                uuid=self.uuid, permit=self.target.get('permit'),
                offset=self.target.get('offset', 0),
                tty=bool(self.target.get('tty')), size_key=self._size_key)
        except node.Unreachable as e:
            LOG.warning('No way to the node for an attach to %(uuid)s: '
                        '%(err)s', {'uuid': self.uuid, 'err': e})
            self._there = False
            raise StreamRefused(502, 'the container runtime could not be '
                                     'reached on its node')
        found = self._there.look()
        if found is None:
            raise StreamRefused(502, 'the container runtime could not be '
                                     'reached, or no longer has this '
                                     'container')
        self._first = (found[0], found[1])
        if (found[1] != api_pb2.ContainerState.CONTAINER_RUNNING and
                not self.target.get('before_start')):
            raise StreamRefused(409, 'the container is not running')

    def _look(self):
        """(the runtime's id for the container, its state, its code)."""
        return self._there.look()

    def _send_log(self):
        frames = [channel.frame(
            channel.STDERR if stream == b'stderr' and
            not self.target.get('tty') else channel.STDOUT, text)
            for stream, text in self._there.read_records()]
        if frames:
            self._to_client(frames)

    def _join(self):
        url = self._there.join()
        if not url:
            return False
        self.target['url'] = url
        super(CriAttachStream, self).connect()
        return True

    def _until_it_runs(self):
        """Join the runtime's stream once the container runs.

        False when there is nothing to join: the client left, or the
        container was over first, in which case the client has been sent
        all it wrote and how it ended.
        """
        deadline = time.time() + self.START_WAIT
        exited = api_pb2.ContainerState.CONTAINER_EXITED
        looked = 0
        while True:
            wlist = [self.handler.request] if self.handler.send_parts else []
            ins, outs, _x = select.select([self.handler.request], wlist, [],
                                          self.LOOK_INTERVAL)
            if outs:
                self.handler.send_frames()
            if ins:
                messages, closed = self.handler.recv_frames()
                for message in messages:
                    if not self._from_client(message):
                        return False
                if closed:
                    LOG.debug('Client left an attach before the start')
                    return False
            if time.time() - looked < self.LOOK_INTERVAL:
                continue
            looked = time.time()
            found = self._look()
            if found is None:
                self._end_with(channel.failure(
                    'the container is gone', reason='NotFound'))
                return False
            container_id, state, code = found
            if state == api_pb2.ContainerState.CONTAINER_RUNNING:
                # Read up to here first: what comes over the stream
                # begins where it is joined.
                self._send_log()
                if self._join():
                    return True
            elif state == exited and self._first != (container_id,
                                                     exited):
                # Ran and was over before it could be joined. A container
                # that had exited before this began is another matter: it
                # is about to be started, as another one.
                time.sleep(self.LOOK_INTERVAL)
                self._send_log()
                self._end_with(channel.exit_code(code))
                return False
            else:
                self._send_log()
            if time.time() >= deadline:
                self._end_with(channel.failure(
                    'the container was not started within %d seconds'
                    % self.START_WAIT, reason='Timeout'))
                return False

    def relay(self):
        if not self._until_it_runs():
            return
        if self.target.get('tty'):
            # A terminal's output is not lines, and the log has it only
            # line by line: read from the stream, as it is written.
            super(CriAttachStream, self).relay()
        else:
            self._relay_from_the_log()

    def _relay_from_the_log(self):
        """Carry the input over the stream and read the output in the log.

        ⚠️ The runtime's stream cannot be read for it: when the input
        ends the runtime lets go of the output as well, so what `cat`
        answered to a file piped into it was never sent -- and ending the
        input is what this session is for. The log has all of it, and has
        it after the stream is gone, until the container has stopped.
        """
        self._room = socket.socketpair()
        for end in self._room:
            end.setblocking(False)
        self._writer = threading.Thread(target=self._write_stdin,
                                        daemon=True)
        self._writer.start()
        backend = self.backend.sock
        exited = api_pb2.ContainerState.CONTAINER_EXITED
        looked = time.time()
        while True:
            rlist = [self._room[0]] if self._waiting else [
                self.handler.request]
            if backend is not None:
                rlist.append(backend)
            wlist = [self.handler.request] if self.handler.send_parts else []
            ins, outs, _x = select.select(rlist, wlist, [],
                                          self.LOOK_INTERVAL)
            if outs:
                self.handler.send_frames()
            self._keep_alive()
            if self._room[0] in ins:
                try:
                    self._room[0].recv(4096)
                except OSError:
                    pass
            self._hand_on()
            if self.handler.request in ins:
                messages, closed = self.handler.recv_frames()
                for message in messages:
                    if not self._from_client(message):
                        return
                if closed:
                    LOG.debug('Client left an attach')
                    return
            if backend is not None and backend in ins:
                try:
                    opcode, _data = self.backend.recv_data()
                except (OSError, websocket.WebSocketException):
                    opcode = websocket.ABNF.OPCODE_CLOSE
                if opcode == websocket.ABNF.OPCODE_CLOSE:
                    # The input ended, or the container did.
                    backend = None
            self._send_log()
            if time.time() - looked < self.LOOK_INTERVAL:
                continue
            looked = time.time()
            found = self._look()
            if found is None:
                self._end_with(channel.failure(
                    'the container is gone', reason='NotFound'))
                return
            if found[1] == exited:
                # What it wrote last may reach the log after it is said
                # to have stopped.
                time.sleep(self.LOOK_INTERVAL)
                self._send_log()
                self._end_with(channel.exit_code(found[2]))
                return

    def end_command(self):
        # A client that leaves an attach has not asked the container to
        # stop; and before the start there is nothing to end.
        pass

    def _ended_unsaid(self):
        """The runtime ends an attach without a word: say how it ended."""
        deadline = time.time() + EXIT_CODE_WAIT
        exited = api_pb2.ContainerState.CONTAINER_EXITED
        while True:
            found = self._look()
            if found is not None and found[1] == exited:
                self._end_with(channel.exit_code(found[2]))
                return
            if time.time() >= deadline:
                self._end_with(channel.failure(self.NO_CODE))
                return
            time.sleep(0.1)

    def close(self):
        super(CriAttachStream, self).close()


class _DockerFrames(object):
    """Docker's multiplexed exec stream, read as it arrives.

    Each frame is a stream byte, three zero bytes and a big-endian length;
    the payload is passed on as soon as any of it is here rather than
    once all of it is, which is what makes this a stream.
    """

    CHANNELS = {1: channel.STDOUT, 2: channel.STDERR}

    def __init__(self):
        self._header = b''
        self._stream = None
        self._left = 0

    def feed(self, data):
        frames = []
        view = memoryview(data)
        while view:
            if self._left == 0:
                need = 8 - len(self._header)
                self._header += bytes(view[:need])
                view = view[need:]
                if len(self._header) < 8:
                    break
                stream, length = struct.unpack('>BxxxL', self._header)
                self._header = b''
                self._stream = self.CHANNELS.get(stream, channel.STDOUT)
                self._left = length
                continue
            chunk = bytes(view[:self._left])
            view = view[len(chunk):]
            self._left -= len(chunk)
            frames.append(channel.frame(self._stream, chunk))
        return frames


class _Refusal(object):
    """What a runtime wrote for a command it could not start, held back.

    The daemon starts an exec by taking the connection, and has nowhere
    left to say that the start failed but the stream: the runtime's own
    account of it arrives as the command's output. From a runtime in a
    sandbox that account is its error with every frame of its stack --
    the names of its functions, crates and threads -- written to a
    tenant's terminal (production, 2026-12-11: `docker exec -w /nonexist
    c pwd`, and any command that is not there). It is kept from the
    client, and one line said in its place when the stream ends.

    Two things together tell it from a command's output: how the stream
    begins, and the runtime's own record that no process was started.
    How it begins alone is what a command may print -- a log of such a
    failure, read back -- and that was swallowed and its exit code made
    126 (production, the same day).
    """

    #: How such an account begins.
    SIGN = b'Others("failed to handle message'
    #: As much of one as is kept to find its reason in.
    KEPT = 16 * 1024
    #: The reason within it: the first line of what the sandbox said.
    REASON = re.compile(rb'message: \\"(.*?)(?:\\\\n|\\")')

    def __init__(self, frames, started=None, workdir=None):
        self.frames = frames
        # The directory the command was to start in, where one was
        # asked for.
        self.workdir = workdir
        # Whether the runtime started a process for this exec. Asked
        # once, and only of a stream that begins as a refusal does.
        self.started = started or (lambda: False)
        self.held = []
        self.seen = b''
        # None until enough has been read to tell.
        self.refused = None

    def feed(self, data):
        out = self.frames.feed(data)
        if self.refused is False:
            return out
        for said in out:
            if said[:1] in (bytes((channel.STDOUT,)),
                            bytes((channel.STDERR,))):
                self.seen = (self.seen + said[1:])[:self.KEPT]
        if self.refused:
            return []
        self.held.extend(out)
        if self.seen.startswith(self.SIGN):
            if self.started():
                # A command's own words, which happen to be these.
                self.refused = False
                return self.flush()
            self.refused, self.held = True, []
            return []
        if self.SIGN.startswith(self.seen):
            return []
        self.refused = False
        return self.flush()

    def flush(self):
        """What was held of a stream that turned out to be output."""
        held, self.held = self.held, []
        return held

    def reason(self):
        found = self.REASON.search(self.seen)
        said = found.group(1).decode('utf-8', 'replace') if found else ''
        said = ''.join(c for c in said if c.isprintable())[:200].strip()
        if self.workdir and said.startswith('ENOENT'):
            # A command that is not there is said by its name; with a
            # directory asked for, what is missing is the directory.
            # docker's sentence for it.
            return ('chdir to cwd ("%s") set in config.json failed: no '
                    'such file or directory' % self.workdir)
        # A program's name can come in quotes, where REASON would stop.
        refused = refusals.program(self.seen.decode('utf-8', 'replace'))
        if refused:
            return refused[1]
        return said or 'the runtime gave no reason'

    def code(self):
        """docker's: 127 for a command that is not there, else 126."""
        return 127 if 'not found' in self.reason() else 126

    def words(self):
        return _not_started(self.reason())


class DockerExecStream(ExecStream):
    """An exec on a docker daemon, translated to the channel protocol."""

    #: Set by _frames for an exec: what tells a refusal from output.
    _refusal = None

    NO_CODE = 'the command ended but its exit code could not be read'

    def connect(self):
        url = self.target['url']
        kwargs = {}
        if url.startswith('https'):
            kwargs = {'ca_cert': CONF.docker.ca_file,
                      'client_key': CONF.docker.key_file,
                      'client_cert': CONF.docker.cert_file}
        self.exec_id = self.target['exec_id']
        try:
            self.docker = docker_utils.DockerHTTPClient(
                url, CONF.docker.docker_remote_api_version,
                CONF.docker.default_timeout, **kwargs)
            info = self.docker.exec_inspect(self.exec_id)
        except Exception as e:
            LOG.warning('Could not reach the docker daemon for a streamed '
                        'exec: %s', e)
            raise StreamRefused(502, 'the container runtime could not be '
                                     'reached, or no longer has this exec')
        if info.get('Running') or info.get('ExitCode') is not None:
            # Started once already: docker starts an exec only once.
            raise StreamRefused(403, 'this exec has been used already')
        self.sock = None
        self._started = False

    def _start(self):
        sock, self.head = docker_utils.start_exec(
            self.docker, self.exec_id, tty=bool(self.target.get('tty')))
        self._keep = sock
        # docker-py hands back the TLS socket itself, or a SocketIO around
        # a plain one.
        self.sock = getattr(sock, '_sock', sock)
        self.sock.setblocking(False)
        self._started = True

    def _frames(self):
        # On a terminal there is one stream and no frames around it.
        self._refusal = _Refusal(
            _Unframed() if self.target.get('tty') else _DockerFrames(),
            started=self._was_started,
            workdir=self.target.get('workdir'))
        return self._refusal

    def _was_started(self):
        """Whether the daemon has a process for this exec, or had one.

        One it could not start has no pid and is not running. Not known
        is taken for not started: what is then held back is a stream
        that begins as a runtime's stack does.
        """
        try:
            info = self.docker.exec_inspect(self.exec_id)
        except Exception as e:
            LOG.warning('Could not ask whether streamed exec %(id)s was '
                        'started: %(err)s', {'id': self.exec_id, 'err': e})
            return False
        return bool(info.get('Pid') or info.get('Running'))

    def end_command(self):
        # The daemon has no call that stops an exec; the node does, see
        # DockerDriver._kill_exec.
        try:
            ctx = zun_context.get_admin_context(all_projects=True)
            rpcapi.API(context=ctx).container_exec_kill(
                ctx, self.payload['host'], self.exec_id)
        except Exception as e:
            LOG.warning('Could not ask %(host)s to kill streamed exec '
                        '%(id)s: %(err)s',
                        {'host': self.payload['host'], 'id': self.exec_id,
                         'err': e})

    def _exit_code(self):
        deadline = time.time() + EXIT_CODE_WAIT
        while True:
            info = self.docker.exec_inspect(self.exec_id)
            if not info.get('Running') or time.time() >= deadline:
                return info.get('ExitCode')
            time.sleep(0.1)

    def _read(self):
        """What the daemon has sent, b'' at its end, None for nothing yet.

        A connection that fails is not an end: what the command wrote after
        it is lost, and saying Success would hand the client a truncated
        output as a whole one. StreamBroken says it was cut.
        """
        try:
            data = self.sock.recv(65536)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError,
                BlockingIOError):
            return None
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return None
            LOG.warning('Reading streamed exec %(id)s failed: %(err)r',
                        {'id': self.exec_id, 'err': e})
            raise StreamBroken()
        return data

    def _write(self, data):
        """How much of `data` the daemon took; 0 when it took none yet."""
        try:
            return self.sock.send(data)
        except (ssl.SSLWantReadError, ssl.SSLWantWriteError,
                BlockingIOError):
            return 0

    def _close_stdin(self):
        # Half closed, as `docker exec -i` does: the daemon closes the
        # command's stdin when its copy of ours ends. Through a dup, because
        # shutting down a TLS socket in Python also drops its TLS state, and
        # the output still has to be read through it.
        if self.target.get('tty'):
            # Not for a terminal: the daemon ends the output with it, and
            # what the command goes on to print is lost. A terminal has no
            # end of input but the one typed on it, and the CRI runtimes
            # pass none on either.
            return
        raw = socket.socket(fileno=os.dup(self.sock.fileno()))
        try:
            raw.shutdown(socket.SHUT_WR)
        finally:
            raw.close()

    def relay(self):
        try:
            if not self._started:
                self._start()
        except Exception as e:
            LOG.warning('Could not start streamed exec %(id)s: %(err)s',
                        {'id': self.exec_id, 'err': e})
            self._end_with(channel.failure('the command could not be '
                                           'started'))
            return
        frames = self._frames()
        # The start of the output, read with the upgrade's headers.
        self._to_client(frames.feed(self.head))
        # What the daemon sent, said when it ends: the daemon has been seen
        # to end a stream short of what the command wrote, with the exec's
        # exit code still 0, and this is what tells that apart from a loss
        # anywhere after it.
        self.received = len(self.head)
        self.started_at = time.time()
        stdin = bytearray()
        close_stdin = False
        while True:
            readable_backend = (self._pending(self.handler) <
                                CONF.websocket_proxy.stream_buffer_limit)
            rlist = [self.handler.request]
            if readable_backend:
                rlist.append(self.sock)
            wlist = []
            if stdin or close_stdin:
                wlist.append(self.sock)
            if self.handler.send_parts:
                wlist.append(self.handler.request)
            # TLS may hold a decrypted record select cannot see.
            wait = 0 if (readable_backend and
                         getattr(self.sock, 'pending', lambda: 0)()) else 1
            ins, outs, _x = select.select(rlist, wlist, [], wait)
            if (self.timed_out and
                    time.time() > self.expired_at + KILL_GRACE):
                # Asked to be killed and still running: the client is told
                # now rather than for as long as the command lasts.
                self._end_with(channel.timeout(self.timeout))
                return
            if self.handler.request in outs:
                self.handler.send_frames()
            self._keep_alive()
            if self.handler.request in ins:
                messages, closed = self.handler.recv_frames()
                for message in messages:
                    if not message or not self.stdin:
                        continue
                    if message[0] == channel.STDIN:
                        stdin += message[1:]
                    elif message[0] == channel.CLOSE:
                        close_stdin = True
                if closed:
                    LOG.debug('Client left streamed exec %s', self.exec_id)
                    self.end_command()
                    return
            if stdin and self.sock in outs:
                del stdin[:self._write(bytes(stdin))]
            if close_stdin and not stdin:
                self._close_stdin()
                close_stdin = False
            if readable_backend and (self.sock in ins or wait == 0):
                try:
                    data = self._read()
                except StreamBroken:
                    self.end_command()
                    self._end_with(channel.failure(
                        'the connection to the container runtime failed; '
                        'the output is incomplete'))
                    return
                if data == b'':
                    self._finish()
                    return
                if data:
                    self.received += len(data)
                    self._to_client(frames.feed(data))

    def _finish(self):
        if self.timed_out:
            self._end_with(channel.timeout(self.timeout))
            return
        refusal = self._refusal
        if refusal is not None and refusal.refused:
            LOG.info('Streamed exec %(id)s could not be started: %(why)s',
                     {'id': self.exec_id, 'why': refusal.reason()})
            self._to_client([channel.frame(channel.STDERR,
                                           refusal.words())])
            self._end_with(channel.exit_code(refusal.code()))
            return
        if refusal is not None:
            # Short enough to have been the start of one, and was not.
            self._to_client(refusal.flush())
        try:
            code = self._exit_code()
        except Exception as e:
            LOG.warning('Could not read the exit code of streamed exec '
                        '%(id)s: %(err)s', {'id': self.exec_id, 'err': e})
            code = None
        LOG.info('Streamed exec %(id)s ended after %(secs).1f s: '
                 '%(bytes)d bytes from the docker daemon, exit code %(code)s',
                 {'id': self.exec_id, 'secs': time.time() - self.started_at,
                  'bytes': self.received, 'code': code})
        if code is None:
            self._end_with(channel.failure(self.NO_CODE))
        else:
            self._end_with(channel.exit_code(code))

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        try:
            self.docker.close()
        except Exception:
            pass


class _Unframed(object):
    """What a container with a terminal writes: one stream, no frames."""

    @staticmethod
    def feed(data):
        return [channel.frame(channel.STDOUT, bytes(data))] if data else []


class DockerAttachStream(DockerExecStream):
    """A container's own process, attached to over the daemon's stream.

    The daemon serves an attach two ways. Its websocket, which the other
    attach hands out, carries bytes and has no way to end the input but
    to close: a client piping a file into `tar xf -` could not say the
    file had ended, the command waited until the client gave up, and what
    it printed after that had nowhere to go. On the daemon's own stream
    the input is shut and the output read on, so that is the one used
    here, in the framing of a streamed exec.
    """

    NO_CODE = ('the session ended and the container did not: it can be '
               'attached to again')

    def connect(self):
        url = self.target['url']
        kwargs = {}
        if url.startswith('https'):
            kwargs = {'ca_cert': CONF.docker.ca_file,
                      'client_key': CONF.docker.key_file,
                      'client_cert': CONF.docker.cert_file}
        # Named as the exec is, for what the two share to log it by.
        self.exec_id = self.target['container_id']
        try:
            self.docker = docker_utils.DockerHTTPClient(
                url, CONF.docker.docker_remote_api_version,
                CONF.docker.default_timeout, **kwargs)
            state = self.docker.inspect_container(self.exec_id)['State']
        except Exception as e:
            LOG.warning('Could not reach the docker daemon for an attach '
                        'stream: %s', e)
            raise StreamRefused(502, 'the container runtime could not be '
                                     'reached, or no longer has this '
                                     'container')
        self.sock = None
        self._started = False
        if self.target.get('before_start'):
            # About to be started by whoever asked, who does that once
            # this is answered: attached to now and not after the
            # upgrade, so that nothing it writes is missed.
            try:
                self._start()
            except Exception as e:
                LOG.warning('Could not attach to container %(id)s before '
                            'its start: %(err)s',
                            {'id': self.exec_id, 'err': e})
                raise StreamRefused(502, 'the container could not be '
                                         'attached to')
        elif not state.get('Running'):
            raise StreamRefused(409, 'the container is not running')

    def _start(self):
        sock, self.head = docker_utils.start_attach(
            self.docker, self.exec_id, logs=bool(self.target.get('logs')))
        self._keep = sock
        self.sock = getattr(sock, '_sock', sock)
        self.sock.setblocking(False)
        self._started = True

    def _frames(self):
        return _Unframed() if self.target.get('tty') else _DockerFrames()

    def end_command(self):
        # A client that leaves an attach has not asked the container to
        # stop. Its end of the daemon's stream is closed with it, which
        # ends the input of a container made to take one client's.
        pass

    def _exit_code(self):
        deadline = time.time() + EXIT_CODE_WAIT
        while True:
            state = self.docker.inspect_container(self.exec_id)['State']
            if not state.get('Running') and not state.get('Restarting'):
                return state.get('ExitCode')
            if time.time() >= deadline:
                return None
            time.sleep(0.1)


def refuse(handler, error):
    """Answer the upgrade with an HTTP error the client can read."""
    if isinstance(error, exception.InvalidWebsocketToken):
        code, reason = 403, 'invalid or expired token'
    elif isinstance(error, StreamRefused):
        code, reason = error.code, error.reason
    else:
        code, reason = 400, str(error)
    body = (reason + '\n').encode('utf-8')
    handler.send_response(code)
    handler.send_header('Content-Type', 'text/plain; charset=utf-8')
    handler.send_header('Content-Length', str(len(body)))
    handler.send_header('Connection', 'close')
    handler.end_headers()
    handler.wfile.write(body)
