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

"""API 1.59: a streamed exec's token, frames and handshake."""

import json
import queue
import socket
import struct
import threading
import time
from unittest import mock
import websocket

from websockify import websockifyserver

from zun.common import exception
from zun.tests import base
from zun.websocket import channel
from zun.websocket import exec_stream
from zun.websocket import exec_token
from zun.websocket import websocketproxy


class TestExecToken(base.TestCase):

    def setUp(self):
        super(TestExecToken, self).setUp()
        self.config(exec_token_key='s3cret', group='websocket_proxy')

    def test_what_is_sealed_is_what_is_opened(self):
        payload = {'uuid': 'u', 'target': {'kind': 'cri',
                                           'url': 'http://127.0.0.1:1/x'}}
        token = exec_token.seal(payload)

        self.assertEqual(payload, exec_token.open_token(token))
        # Sealed, not only signed: the runtime's address is not readable.
        self.assertNotIn('127.0.0.1', token)

    def test_another_secret_opens_nothing(self):
        token = exec_token.seal({'uuid': 'u'})
        self.config(exec_token_key='other', group='websocket_proxy')

        self.assertRaises(exception.InvalidWebsocketToken,
                          exec_token.open_token, token)

    def test_an_old_token_opens_nothing(self):
        token = exec_token.seal({'uuid': 'u'})
        self.config(exec_token_ttl=1, group='websocket_proxy')

        with mock.patch('time.time', return_value=time.time() + 5):
            self.assertRaises(exception.InvalidWebsocketToken,
                              exec_token.open_token, token)

    def test_garbage_opens_nothing(self):
        for token in ('', 'garbage', '中'):
            self.assertRaises(exception.InvalidWebsocketToken,
                              exec_token.open_token, token)

    def test_without_a_secret_streaming_is_refused(self):
        self.config(exec_token_key=None, group='websocket_proxy')

        self.assertRaises(exception.Conflict, exec_token.ensure_enabled)


class TestChannel(base.TestCase):

    def _status(self, frame):
        self.assertEqual(channel.ERROR, frame[0])
        return json.loads(frame[1:])

    def test_an_exit_code_is_said_the_way_kubelet_says_it(self):
        self.assertEqual('Success',
                         self._status(channel.exit_code(0))['status'])
        status = self._status(channel.exit_code(3))
        self.assertEqual('NonZeroExitCode', status['reason'])
        self.assertEqual([{'reason': 'ExitCode', 'message': '3'}],
                         status['details']['causes'])

    def test_a_timeout_has_a_reason_of_its_own(self):
        status = self._status(channel.timeout(5))
        self.assertEqual(('Failure', 'Timeout'),
                         (status['status'], status['reason']))


def _docker(stream, data):
    return struct.pack('>BxxxL', stream, len(data)) + data


class TestDockerFrames(base.TestCase):

    def test_frames_are_passed_on_as_they_arrive(self):
        wire = _docker(1, b'hello') + _docker(2, b'oops') + \
            _docker(1, b'x' * 10)
        frames = exec_stream._DockerFrames()
        got = []
        # One byte at a time: headers and payloads split anywhere.
        for i in range(len(wire)):
            got.extend(frames.feed(wire[i:i + 1]))

        out = b''.join(f[1:] for f in got if f[0] == channel.STDOUT)
        err = b''.join(f[1:] for f in got if f[0] == channel.STDERR)
        self.assertEqual(b'hello' + b'x' * 10, out)
        self.assertEqual(b'oops', err)

    def test_a_large_frame_is_not_held_back(self):
        frames = exec_stream._DockerFrames()
        got = frames.feed(_docker(1, b'z' * 100)[:50])

        self.assertEqual(channel.frame(channel.STDOUT, b'z' * 42), got[0])


class _SlowClient(object):
    """websockify's queue for a client slower than the command.

    New frames find the socket full and wait; a later call, made when the
    socket is writable again, sends one.
    """

    def __init__(self):
        self.send_parts = []
        self.sent = []
        self.request = mock.Mock()

    def send_frames(self, bufs=None):
        if bufs:
            self.send_parts.extend(bufs)
        elif self.send_parts:
            self.sent.append(self.send_parts.pop(0))
        return bool(self.send_parts)


class TestTheEnd(base.TestCase):

    @mock.patch('select.select')
    def test_what_is_queued_reaches_the_client_before_it_closes(self, sel):
        """Lost before: 160 KiB from 32 MiB, and the Status after it."""
        client = _SlowClient()
        stream = exec_stream.ExecStream({'target': {}})
        stream.close = mock.Mock()

        def relay():
            for i in range(5):
                stream._to_client([b'\x01%d' % i])
            stream._end_with(channel.exit_code(0))
        stream.relay = relay

        stream.run(client)

        self.assertEqual(6, len(client.sent))
        self.assertEqual(channel.ERROR, client.sent[-1][0])
        stream.close.assert_called_once_with()

    @mock.patch.object(exec_stream, 'DRAIN_TIMEOUT', 0)
    def test_a_client_that_never_reads_is_not_waited_for_forever(self):
        client = _SlowClient()
        client.send_frames = lambda bufs=None: True
        client.send_parts = [b'x']
        stream = exec_stream.ExecStream({'target': {}})
        stream.handler = client

        stream._drain()


class TestCriStream(base.TestCase):

    def _stream(self, protocol, stdin=True):
        stream = exec_stream.CriExecStream(
            {'target': {'kind': 'cri', 'url': 'http://x'}, 'stdin': stdin})
        stream.protocol = protocol
        stream.handler = mock.Mock(send_parts=[])
        stream.backend = mock.Mock()
        return stream

    def test_closing_stdin_on_a_v4_runtime_fails_at_once(self):
        """Passed on, a v4 runtime ignores it and the command never ends."""
        stream = self._stream(channel.V4)

        self.assertFalse(stream._from_client(bytes((channel.CLOSE, 0))))

        sent = stream.handler.send_frames.call_args.args[0][0]
        self.assertEqual('BadRequest', json.loads(sent[1:])['reason'])
        self.assertTrue(stream._stdin.empty())

    def test_closing_stdin_on_a_v5_runtime_is_passed_on(self):
        stream = self._stream(channel.V5)

        self.assertTrue(stream._from_client(bytes((channel.CLOSE, 0))))

        self.assertEqual(bytes((channel.CLOSE, 0)),
                         stream._stdin.get_nowait())

    def test_the_end_of_input_of_a_command_s_terminal_is_kept(self):
        stream = self._stream(channel.V5)
        stream.target['tty'] = True

        self.assertTrue(stream._from_client(bytes((channel.CLOSE, 0))))

        self.assertTrue(stream._stdin.empty())

    def test_the_end_of_input_of_an_attached_terminal_is_kept(self):
        # Told, the runtime lets go of the output with the input.
        for tty in (True, False):
            for protocol in (channel.V4, channel.V5):
                stream = exec_stream.CriAttachStream(
                    {'target': {'kind': 'cri-attach', 'uuid': 'u',
                                'tty': tty}, 'stdin': True})
                stream.protocol = protocol
                stream.handler = mock.Mock(send_parts=[])

                goes_on = stream._from_client(bytes((channel.CLOSE, 0)))

                self.assertEqual(tty or protocol == channel.V5, goes_on)
                self.assertEqual(tty or protocol == channel.V4,
                                 stream._stdin.empty())
                stream._from_client(bytes((channel.STDIN,)) + b'x')
                self.assertFalse(stream._stdin.empty())

    def test_no_stdin_when_none_was_asked_for(self):
        stream = self._stream(channel.V5, stdin=False)

        stream._from_client(bytes((channel.STDIN,)) + b'x')

        self.assertTrue(stream._stdin.empty())

    def test_input_is_handed_on_in_the_order_it_came(self):
        stream = self._stream(channel.V5)
        stream._stdin = queue.Queue(2)
        frames = [bytes((channel.STDIN,)) + b'%d' % i for i in range(5)]

        for frame in frames:
            self.assertTrue(stream._from_client(frame))
        # The runtime is behind: the rest waits here, and nothing waited.
        self.assertEqual(frames[2:], list(stream._waiting))
        taken = [stream._stdin.get_nowait(), stream._stdin.get_nowait()]
        stream._hand_on()
        taken += [stream._stdin.get_nowait(), stream._stdin.get_nowait()]
        stream._hand_on()
        taken.append(stream._stdin.get_nowait())

        self.assertEqual(frames, taken)
        self.assertFalse(stream._waiting)

    def test_a_command_that_left_its_input_unread_still_ends(self):
        """The runtime stops reading and says how the command ended.

        Handed on by waiting, the input held the one loop there is, the
        status was read by nobody, and the client waited for good: every
        other time with 3 MB piped into `sh -c 'exit 3'`.
        """
        unread = threading.Event()
        self.addCleanup(unread.set)
        ours, runtime = socket.socketpair()
        client, theirs = socket.socketpair()
        for end in (ours, runtime, client, theirs):
            self.addCleanup(end.close)
        said = [(websocket.ABNF.OPCODE_BINARY, channel.exit_code(3)),
                (websocket.ABNF.OPCODE_CLOSE, b'')]

        backend = mock.Mock(sock=ours)
        backend.send_binary.side_effect = lambda message: unread.wait()
        backend.recv_data.side_effect = lambda: said.pop(0)
        runtime.send(b'.')

        handler = _SlowClient()
        handler.request = client
        handler.send_ping = mock.Mock()
        piped = [[bytes((channel.STDIN,)) + b'x' * 1024] *
                 (exec_stream.STDIN_QUEUE * 4)]
        handler.recv_frames = lambda: (piped.pop() if piped else [], None)
        theirs.send(b'.')

        stream = exec_stream.CriExecStream(
            {'target': {'kind': 'cri', 'url': 'http://x'}, 'stdin': True})
        stream.protocol = channel.V5
        stream.backend = backend

        failed = []

        def run():
            try:
                stream.run(handler)
            except Exception as e:
                failed.append(e)
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(10)

        self.assertFalse(worker.is_alive(), 'the stream never ended')
        self.assertEqual([], failed)
        self.assertIn(channel.exit_code(3), handler.sent)

    @mock.patch('websocket.create_connection')
    def test_a_runtime_that_names_no_subprotocol_is_v4(self, connect):
        connect.return_value = mock.Mock(subprotocol=None)
        stream = exec_stream.CriExecStream(
            {'target': {'kind': 'cri', 'url': 'http://127.0.0.1:9/exec/t'}})
        stream.connect()

        self.assertEqual(channel.V4, stream.protocol)
        self.assertEqual('ws://127.0.0.1:9/exec/t', connect.call_args.args[0])
        self.assertEqual([channel.V5, channel.V4],
                         connect.call_args.kwargs['subprotocols'])


class TestAStartTheRuntimeRefused(base.TestCase):
    """`docker exec -w /nonexist c pwd`, as a sandbox's runtime tells it."""

    SAID = (b'Others("failed to handle message handler TaskRequest\\n\\n'
            b'Caused by:\\n    0: start process\\n    1: start\\n    '
            b'4: rpc status: Status { code: INTERNAL, message: '
            b'\\"ENOENT: No such file or directory\\\\n\\\\nStack '
            b'backtrace:\\\\n   0: <unknown>\\\\n   6: <agent::kata::'
            b'KataAgent as agent::Agent>::exec_process\\\\n\\" }")\r\n')

    def _framed(self, payload, stream=1):
        return struct.pack('>BxxxI', stream, len(payload)) + payload

    def test_its_account_of_itself_is_kept_from_the_client(self):
        refusal = exec_stream._Refusal(exec_stream._DockerFrames())

        # However it is cut up on the way.
        sent = []
        whole = self._framed(self.SAID[:20]) + self._framed(self.SAID[20:])
        for at in range(0, len(whole), 7):
            sent += refusal.feed(whole[at:at + 7])

        self.assertEqual([], sent)
        self.assertIs(True, refusal.refused)
        self.assertEqual(
            b'OCI runtime exec failed: exec failed: unable to start '
            b'container process: ENOENT: No such file or directory\r\n',
            refusal.words())
        self.assertNotIn(b'KataAgent', refusal.words())
        self.assertEqual(126, refusal.code())

    def test_a_command_that_is_not_there_is_127(self):
        refusal = exec_stream._Refusal(exec_stream._Unframed())

        refusal.feed(self.SAID.replace(
            b'ENOENT: No such file or directory',
            b'the file nosuchcmd was not found'))

        self.assertEqual(127, refusal.code())
        self.assertIn(b'exec: "nosuchcmd": executable file not found in $PATH',
                      refusal.words())

    def test_what_a_command_prints_is_passed_on_as_it_arrives(self):
        refusal = exec_stream._Refusal(exec_stream._DockerFrames())

        first = refusal.feed(self._framed(b'hello\n'))
        second = refusal.feed(self._framed(b'world\n', stream=2))

        self.assertEqual([channel.frame(channel.STDOUT, b'hello\n')], first)
        self.assertEqual([channel.frame(channel.STDERR, b'world\n')],
                         second)
        self.assertIs(False, refusal.refused)

    def test_output_that_only_begins_like_one_is_not_lost(self):
        refusal = exec_stream._Refusal(exec_stream._DockerFrames())

        self.assertEqual([], refusal.feed(self._framed(b'Others')))
        # It went another way: all of it is the command's.
        self.assertEqual(
            [channel.frame(channel.STDOUT, b'Others'),
             channel.frame(channel.STDOUT, b' are here\n')],
            refusal.feed(self._framed(b' are here\n')))
        # And one that ended while it could still have been.
        short = exec_stream._Refusal(exec_stream._DockerFrames())
        short.feed(self._framed(b'Oth'))
        self.assertEqual([channel.frame(channel.STDOUT, b'Oth')],
                         short.flush())

    def test_a_directory_asked_for_and_not_there_is_named(self):
        # `docker exec -w /nonexist c pwd` said only "No such file or
        # directory", of nothing.
        refusal = exec_stream._Refusal(exec_stream._DockerFrames(),
                                       workdir='/nonexist')
        refusal.feed(self._framed(self.SAID))

        self.assertEqual(
            b'OCI runtime exec failed: exec failed: unable to start '
            b'container process: chdir to cwd ("/nonexist") set in '
            b'config.json failed: no such file or directory\r\n',
            refusal.words())
        self.assertEqual(126, refusal.code())

    def test_a_command_that_ran_and_printed_those_words_keeps_them(self):
        # `sh -c 'echo "Others(\"failed to handle message ...\")"'`
        # printed nothing and exited 126.
        refusal = exec_stream._Refusal(exec_stream._DockerFrames(),
                                       started=lambda: True)

        first = refusal.feed(self._framed(self.SAID[:10]))
        rest = refusal.feed(self._framed(self.SAID[10:]))
        after = refusal.feed(self._framed(b'more\n'))

        self.assertEqual([], first)
        self.assertEqual(self.SAID, b''.join(f[1:] for f in rest))
        self.assertEqual([channel.frame(channel.STDOUT, b'more\n')], after)
        self.assertIs(False, refusal.refused)

    def _stream(self, inspect):
        stream = exec_stream.DockerExecStream(
            {'target': {'kind': 'docker', 'url': 'https://n:2376',
                        'exec_id': 'e'}})
        stream.exec_id = 'e'
        stream.docker = mock.Mock()
        stream.docker.exec_inspect.side_effect = inspect
        return stream

    def test_started_is_what_the_runtime_has_a_process_for(self):
        for info, started in (({'Pid': 0, 'Running': False}, False),
                              ({'Pid': 3621326, 'Running': False}, True),
                              ({'Pid': 0, 'Running': True}, True)):
            stream = self._stream([info])
            self.assertIs(started, stream._was_started(), info)
        # Not known: held back rather than shown.
        self.assertIs(False, self._stream(OSError('gone'))._was_started())

    @mock.patch.object(exec_stream.DockerExecStream, '_exit_code')
    def test_the_client_is_told_one_line_and_dockers_code(self, exit_code):
        stream = exec_stream.DockerExecStream(
            {'target': {'kind': 'docker', 'url': 'https://n:2376',
                        'exec_id': 'e'}})
        stream.exec_id, stream.timed_out = 'e', False
        stream.docker = mock.Mock()
        stream.docker.exec_inspect.return_value = {'Pid': 0,
                                                   'Running': False}
        stream._to_client = mock.Mock()
        stream._end_with = mock.Mock()
        stream._frames().feed(self._framed(self.SAID))

        stream._finish()

        told = stream._to_client.call_args[0][0]
        self.assertEqual(channel.STDERR, told[0][0])
        self.assertIn(b'ENOENT', told[0])
        stream._end_with.assert_called_once_with(channel.exit_code(126))
        exit_code.assert_not_called()


class TestDockerStream(base.TestCase):

    @mock.patch('zun.container.docker.utils.DockerHTTPClient')
    def test_an_exec_started_once_is_not_started_again(self, client):
        client.return_value.exec_inspect.return_value = {'Running': False,
                                                         'ExitCode': 0}
        stream = exec_stream.DockerExecStream(
            {'target': {'kind': 'docker', 'url': 'https://n:2376',
                        'exec_id': 'e'}})

        e = self.assertRaises(exec_stream.StreamRefused, stream.connect)
        self.assertEqual(403, e.code)

    @mock.patch('zun.container.docker.utils.start_exec')
    def test_on_a_terminal_it_is_started_so_and_read_unframed(self, start):
        sock = mock.Mock(spec=['setblocking'])
        start.return_value = (sock, b'')
        stream = exec_stream.DockerExecStream(
            {'target': {'kind': 'docker', 'url': 'https://n:2376',
                        'exec_id': 'e', 'tty': True}})
        stream.docker, stream.exec_id = mock.sentinel.docker, 'e'

        stream._start()

        start.assert_called_once_with(mock.sentinel.docker, 'e', tty=True)
        # What a terminal writes begins with any byte: \x01\x00... is
        # not the head of a frame here.
        self.assertEqual([channel.frame(channel.STDOUT, b'\x01\x00raw')],
                         stream._frames().feed(b'\x01\x00raw'))

    def test_without_one_the_two_streams_stay_framed(self):
        stream = exec_stream.DockerExecStream(
            {'target': {'kind': 'docker', 'url': 'https://n:2376',
                        'exec_id': 'e'}})

        self.assertIsInstance(stream._frames().frames,
                              exec_stream._DockerFrames)

    def test_a_failed_connection_is_not_a_success(self):
        """Lost output said to be whole is what this must never do."""
        stream = exec_stream.DockerExecStream(
            {'host': 'node1', 'target': {'kind': 'docker', 'url': 'x',
                                         'exec_id': 'e'}})
        stream.exec_id = 'e'
        stream.sock = mock.Mock()
        stream.sock.recv.side_effect = ConnectionResetError()

        self.assertRaises(exec_stream.StreamBroken, stream._read)

    @mock.patch('zun.compute.rpcapi.API')
    def test_the_node_is_asked_to_kill_it(self, rpc):
        stream = exec_stream.DockerExecStream(
            {'host': 'node1', 'target': {'kind': 'docker', 'url': 'x',
                                         'exec_id': 'e'}})
        stream.exec_id = 'e'

        stream.end_command()

        rpc.return_value.container_exec_kill.assert_called_once_with(
            mock.ANY, 'node1', 'e')


class _Client(object):
    """The proxy's client: says what it was scripted to, keeps the rest."""

    def __init__(self, says):
        self.request, self._far = socket.socketpair()
        self._says = list(says)
        self.send_parts = []
        self.got = []
        self._far.send(b'!')

    def recv_frames(self):
        self.request.recv(1)
        return self._says, False

    def send_frames(self, bufs=None):
        self.got.extend(bufs or [])


class TestAttachStream(base.TestCase):
    """An attach in which the input ends and the output goes on.

    `tar xf -` fed through the daemon's websocket never saw its input end
    until the client gave up, and what it printed then was lost
    (production, 2026-12-11).
    """

    TARGET = {'kind': 'docker-attach', 'url': 'http://n:2375',
              'container_id': 'c1', 'tty': False}

    def _stream(self, state, target=None):
        patcher = mock.patch(
            'zun.container.docker.utils.DockerHTTPClient')
        client = patcher.start()
        self.addCleanup(patcher.stop)
        client.return_value.inspect_container.side_effect = (
            lambda _id: {'State': dict(state)})
        stream = exec_stream.open_stream(
            {'uuid': 'u', 'host': 'node1', 'stdin': True,
             'target': target or self.TARGET})
        return stream

    def test_one_that_is_not_running_is_refused(self):
        e = self.assertRaises(exec_stream.StreamRefused, self._stream,
                              {'Running': False})
        self.assertEqual(409, e.code)

    def test_one_about_to_be_started_is_attached_to_at_once(self):
        # Before the upgrade is answered: the client starts it then.
        ours, daemon = socket.socketpair()
        self.addCleanup(daemon.close)
        state = {'Running': False}
        with mock.patch.object(exec_stream.docker_utils, 'start_attach',
                               return_value=(ours, b'')) as start:
            stream = self._stream(state, dict(self.TARGET, tty=True,
                                              before_start=True))
            start.assert_called_once_with(stream.docker, 'c1', logs=False)
            daemon.sendall(b'/ # ')
            state.update(ExitCode=3)
            daemon.shutdown(socket.SHUT_WR)
            client = _Client([])
            stream.run(client)

            # Once: the relay goes on with the connection there is.
            self.assertEqual(1, start.call_count)
        self.assertEqual([channel.frame(channel.STDOUT, b'/ # '),
                          channel.exit_code(3)], client.got)

    def test_one_that_cannot_be_attached_to_is_refused(self):
        with mock.patch.object(exec_stream.docker_utils, 'start_attach',
                               side_effect=OSError('no')):
            e = self.assertRaises(exec_stream.StreamRefused, self._stream,
                                  {'Running': False},
                                  dict(self.TARGET, before_start=True))
        self.assertEqual(502, e.code)

    def test_the_input_is_ended_and_the_output_still_carried(self):
        state = {'Running': True}
        stream = self._stream(state)
        ours, daemon = socket.socketpair()
        self.addCleanup(daemon.close)
        seen = {}

        def the_command():
            # Reads to the end of its input, and only then prints.
            taken = b''
            while True:
                data = daemon.recv(4096)
                if not data:
                    break
                taken += data
            seen['input'] = taken
            daemon.sendall(struct.pack('>BxxxL', 1, 5) + b'done\n')
            daemon.sendall(struct.pack('>BxxxL', 2, 4) + b'err\n')
            state.update(Running=False, ExitCode=7)
            daemon.shutdown(socket.SHUT_WR)

        thread = threading.Thread(target=the_command, daemon=True)
        thread.start()
        client = _Client([channel.frame(channel.STDIN, b'a tar'),
                          bytes((channel.CLOSE, channel.STDIN))])
        with mock.patch.object(exec_stream.docker_utils, 'start_attach',
                               return_value=(ours, b'')) as start:
            stream.run(client)
        thread.join(5)

        start.assert_called_once_with(stream.docker, 'c1', logs=False)
        self.assertEqual(b'a tar', seen['input'])
        self.assertEqual([channel.frame(channel.STDOUT, b'done\n'),
                          channel.frame(channel.STDERR, b'err\n'),
                          channel.exit_code(7)], client.got)

    def test_a_terminal_whose_input_ended_still_prints(self):
        # The daemon ends the output with the input of a terminal: it is
        # not told, and what was typed before still reaches the command.
        state = {'Running': True}
        stream = self._stream(state, dict(self.TARGET, tty=True))
        ours, daemon = socket.socketpair()
        self.addCleanup(daemon.close)
        daemon.settimeout(1)
        seen = []

        def the_daemon():
            try:
                while True:
                    data = daemon.recv(4096)
                    seen.append(data)
                    if not data:
                        break
            except socket.timeout:
                daemon.sendall(b'done\r\n')
            state.update(Running=False, ExitCode=0)
            daemon.shutdown(socket.SHUT_WR)

        thread = threading.Thread(target=the_daemon, daemon=True)
        thread.start()
        client = _Client([channel.frame(channel.STDIN, b'typed'),
                          bytes((channel.CLOSE, channel.STDIN))])
        with mock.patch.object(exec_stream.docker_utils, 'start_attach',
                               return_value=(ours, b'')):
            stream.run(client)
        thread.join(5)

        self.assertEqual([b'typed'], seen)
        self.assertEqual([channel.frame(channel.STDOUT, b'done\r\n'),
                          channel.exit_code(0)], client.got)

    def test_a_terminal_writes_one_stream_and_no_frames(self):
        stream = self._stream({'Running': True},
                              dict(self.TARGET, tty=True))

        self.assertEqual([channel.frame(channel.STDOUT, b'\x01\x00raw')],
                         stream._frames().feed(b'\x01\x00raw'))

    @mock.patch('zun.compute.rpcapi.API')
    def test_a_client_that_leaves_stops_nothing(self, rpc):
        stream = self._stream({'Running': True})

        stream.end_command()

        rpc.assert_not_called()

    def test_a_session_that_ends_with_the_container_running_says_so(self):
        stream = self._stream({'Running': True})
        stream.handler = mock.Mock(send_parts=[])
        stream.received, stream.started_at = 0, time.time()

        with mock.patch.object(exec_stream, 'EXIT_CODE_WAIT', 0):
            stream._finish()

        (sent,), _kw = stream.handler.send_frames.call_args
        self.assertIn(b'can be attached to again', sent[0])


class TestHandshake(base.TestCase):
    """The runtime is dialled before the upgrade is answered."""

    def setUp(self):
        super(TestHandshake, self).setUp()
        self.config(exec_token_key='s3cret', group='websocket_proxy')
        self.handler = mock.Mock(headers={'Host': 'proxy'})
        self.handler.wfile = mock.Mock()

    def _validate(self, uuid, payload):
        token = exec_token.seal(payload)
        self.handler.path = '/?stream=exec&uuid=%s&token=%s' % (uuid, token)
        return websocketproxy.ZunProxyRequestHandlerBase.validate_connection(
            self.handler)

    @mock.patch.object(exec_stream, 'open_stream')
    def test_a_token_for_another_container_is_refused(self, open_stream):
        self.assertRaises(websockifyserver.WebSockifyServer.EClose,
                          self._validate, 'other', {'uuid': 'u'})

        self.handler.send_response.assert_called_once_with(403)
        open_stream.assert_not_called()

    @mock.patch.object(exec_stream, 'open_stream')
    def test_a_runtime_that_refuses_is_a_502_with_a_reason(self, open_stream):
        open_stream.side_effect = exec_stream.StreamRefused(502, 'gone')

        self.assertRaises(websockifyserver.WebSockifyServer.EClose,
                          self._validate, 'u', {'uuid': 'u'})

        self.handler.send_response.assert_called_once_with(502)
        self.assertEqual(b'gone\n',
                         self.handler.wfile.write.call_args.args[0])

    @mock.patch.object(exec_stream, 'open_stream')
    def test_the_stream_is_ready_before_the_upgrade(self, open_stream):
        self._validate('u', {'uuid': 'u'})

        self.assertIs(open_stream.return_value, self.handler.exec_stream)

    @mock.patch.object(exec_stream, 'open_stream')
    def test_under_eventlet_the_runtime_is_dialled_on_its_own_hub(
            self, open_stream):
        order = []
        open_stream.side_effect = lambda p: order.append('dial')
        with mock.patch.object(websocketproxy.monkey_patch,
                               'concurrency_mode_threading',
                               return_value=False), \
                mock.patch('eventlet.hubs.use_hub',
                           side_effect=lambda: order.append('hub')):
            self._validate('u', {'uuid': 'u'})

        self.assertEqual(['hub', 'dial'], order)

    def test_the_connection_ends_with_a_close_frame(self):
        handler = mock.Mock(exec_stream=mock.Mock(spec=exec_stream.ExecStream))
        handler.CClose = websockifyserver.WebSockifyRequestHandler.CClose

        e = self.assertRaises(
            handler.CClose,
            websocketproxy.ZunProxyRequestHandlerBase.new_websocket_client,
            handler)

        handler.exec_stream.run.assert_called_once_with(handler)
        self.assertEqual(1000, e.args[0])

    def test_a_v4_client_is_served_by_a_v5_runtime(self):
        """What qinling asks for: v4 framing, no stdin to close."""
        handler = mock.Mock(exec_stream=mock.Mock(protocol=channel.V5))
        ws = websocketproxy.ExecStreamWebSocket(handler)

        self.assertEqual('v4.channel.k8s.io',
                         ws.select_subprotocol(['v4.channel.k8s.io']))
        self.assertEqual('v5.channel.k8s.io', ws.select_subprotocol(
            ['v4.channel.k8s.io', 'v5.channel.k8s.io']))

    def test_the_answer_says_what_was_negotiated(self):
        handler = mock.Mock(exec_stream=mock.Mock(protocol=channel.V4))
        ws = websocketproxy.ExecStreamWebSocket(handler)

        self.assertEqual(' v4.channel.k8s.io', ws.select_subprotocol(
            ['v5.channel.k8s.io', ' v4.channel.k8s.io']))
        self.assertEqual('binary', ws.select_subprotocol(['binary']))
        # Nothing newer than the runtime speaks is chosen.
        self.assertEqual('', ws.select_subprotocol(['v5.channel.k8s.io']))
        ws.end_headers()
        handler.send_header.assert_called_once_with('X-Zun-Exec-Protocol',
                                                    channel.V4)


class TestKeepAlive(base.TestCase):
    """A quiet command's client is pinged, so nothing between cuts it."""

    def setUp(self):
        super(TestKeepAlive, self).setUp()
        self.stream = exec_stream.ExecStream({'target': {}})
        self.stream.handler = mock.Mock(send_parts=[])
        self.stream._last_sent = time.time() - 61
        p = mock.patch('select.select',
                       side_effect=lambda r, w, x, t: ([], w, []))
        p.start()
        self.addCleanup(p.stop)

    def test_silent_for_a_heartbeat_is_pinged(self):
        self.config(heartbeat=60, group='websocket_proxy')

        self.stream._keep_alive()

        self.stream.handler.send_ping.assert_called_once_with()
        self.assertLess(time.time() - self.stream._last_sent, 1)

    def test_output_is_as_good_as_a_ping(self):
        self.config(heartbeat=60, group='websocket_proxy')
        self.stream._to_client([b'\x01out'])

        self.stream._keep_alive()

        self.stream.handler.send_ping.assert_not_called()

    def test_not_while_frames_wait_to_be_sent(self):
        self.config(heartbeat=60, group='websocket_proxy')
        self.stream.handler.send_parts = [b'queued']

        self.stream._keep_alive()

        self.stream.handler.send_ping.assert_not_called()

    def test_off_by_default(self):
        self.stream._keep_alive()

        self.stream.handler.send_ping.assert_not_called()


class TestTheProxyIsToldTheHeartbeat(base.TestCase):

    @mock.patch('zun.common.service.prepare_service', new=mock.Mock())
    @mock.patch('zun.common.config.parse_args', new=mock.Mock())
    @mock.patch.object(websocketproxy, 'ZunWebSocketProxy')
    def test_attach_and_logs_are_pinged_too(self, proxy):
        from zun.cmd import wsproxy
        self.config(heartbeat=60, group='websocket_proxy')

        wsproxy.main()

        self.assertEqual(60, proxy.call_args.kwargs['heartbeat'])
