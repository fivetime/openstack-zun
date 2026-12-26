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

import os
import socket
import stat
import tempfile
import threading
import time
from unittest import mock

import grpc
from oslo_serialization import jsonutils

import zun.conf
from zun.container.cri import logfiles
from zun.tests import base
from zun.websocket import gate
from zun.websocket import gate_permit
from zun.websocket import node
from zun.websocket import sizes

CONF = zun.conf.CONF

UUID = '0b0f6c4e-3c1e-4d7c-9a51-0d1f1c6b7a10'
OTHER = '7d3b9a52-1f0e-4c55-8a0b-5a2f6c1d9e33'


class _Status(object):
    def __init__(self, state, exit_code=0):
        self.state = state
        self.exit_code = exit_code


class _Runtime(object):
    """What the gate asks the runtime, and what it was asked."""

    def __init__(self):
        self.asked = []
        self.state = 1
        #: Of one container, where it is not the state of them all.
        self.states = {}
        #: Containers the runtime no longer has.
        self.forgotten = set()

    def ContainerStatus(self, request, timeout=None):
        self.asked.append(('status', request.container_id))
        if request.container_id in self.forgotten:
            raise grpc.RpcError()
        return mock.Mock(status=_Status(
            self.states.get(request.container_id, self.state), 3))

    def Attach(self, request, timeout=None):
        self.asked.append(('attach', request.container_id, request.tty,
                           request.stdin, request.stderr))
        return mock.Mock(url='http://127.0.0.1:1/attach/abc')


class _Record(object):
    def __init__(self, container_id='cri-1', interactive=False):
        self.container_id = container_id
        self.interactive = interactive


class GateCase(base.TestCase):

    def setUp(self):
        super(GateCase, self).setUp()
        self.dir = tempfile.mkdtemp()
        self.addCleanup(self._clear)
        self.logs = os.path.join(self.dir, 'logs')
        os.makedirs(self.logs)
        CONF.set_override('cri_log_root', self.logs)
        CONF.set_override('gate_key_file', os.path.join(self.dir, 'key'),
                          group='websocket_proxy')
        CONF.set_override('gate_socket', os.path.join(self.dir, 'gate.sock'),
                          group='websocket_proxy')
        self.runtime = _Runtime()
        self.records = {UUID: _Record()}
        #: Every time the record of a container was asked for.
        self.found = []
        self.server = gate.Gate(CONF.websocket_proxy.gate_socket,
                                runtime=self.runtime, find=self._find)
        thread = threading.Thread(target=self.server.serve_forever,
                                  kwargs={'poll_interval': 0.05},
                                  daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _find(self, uuid):
        self.found.append(uuid)
        return self.records.get(uuid)

    def _clear(self):
        for root, dirs, files in os.walk(self.dir, topdown=False):
            for name in files:
                os.unlink(os.path.join(root, name))
            for name in dirs:
                os.rmdir(os.path.join(root, name))
        os.rmdir(self.dir)

    def _write_log(self, uuid, *lines):
        path = logfiles.current(self.logs, uuid)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'ab') as out:
            for stream, text in lines:
                out.write(b'2026-12-26T00:00:00.0Z %s F %s\n'
                          % (stream, text))

    def _raw(self):
        peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        peer.settimeout(5)
        peer.connect(CONF.websocket_proxy.gate_socket)
        self.addCleanup(peer.close)
        return peer, peer.makefile('rb')

    def _say(self, peer, answers, said):
        peer.sendall(jsonutils.dump_as_bytes(said) + b'\n')
        line = answers.readline()
        return jsonutils.loads(line) if line else None


class TestWhatAPermitOpens(GateCase):

    def test_the_container_it_names_is_looked_at(self):
        there = node.ThroughGate(gate_permit.seal(
            {'uuid': UUID, 'may': ['look']}))
        self.addCleanup(there.close)
        self.assertEqual(('cri-1', 1, 3), there.look())
        self.assertEqual([('status', 'cri-1')], self.runtime.asked)

    def test_a_stream_is_asked_for_as_the_container_was_made(self):
        self.records[UUID] = _Record(interactive=True)
        there = node.ThroughGate(gate_permit.seal(
            {'uuid': UUID, 'may': ['join'], 'tty': False}))
        self.addCleanup(there.close)
        self.assertEqual('http://127.0.0.1:1/attach/abc', there.join())
        self.assertEqual([('attach', 'cri-1', False, True, True)],
                         self.runtime.asked)

    def test_a_terminal_is_asked_for_without_stderr(self):
        there = node.ThroughGate(gate_permit.seal(
            {'uuid': UUID, 'may': ['join'], 'tty': True}))
        self.addCleanup(there.close)
        there.join()
        self.assertEqual([('attach', 'cri-1', True, False, False)],
                         self.runtime.asked)

    def test_its_log_is_read_as_it_grows(self):
        self._write_log(UUID, (b'stdout', b'one'), (b'stderr', b'two'))
        there = node.ThroughGate(gate_permit.seal(
            {'uuid': UUID, 'may': ['read'], 'offset': 0}))
        self.addCleanup(there.close)
        self.assertEqual([(b'stdout', b'one\n'), (b'stderr', b'two\n')],
                         there.read_records())
        self.assertEqual([], there.read_records())
        self._write_log(UUID, (b'stdout', b'three'))
        self.assertEqual([(b'stdout', b'three\n')], there.read_records())

    def test_only_the_stream_asked_for_is_read(self):
        self._write_log(UUID, (b'stdout', b'one'), (b'stderr', b'two'))
        there = node.ThroughGate(gate_permit.seal(
            {'uuid': UUID, 'may': ['read'], 'offset': 0, 'stdout': False}))
        self.addCleanup(there.close)
        self.assertEqual([(b'stderr', b'two\n')], there.read_records())

    def test_a_long_log_comes_in_parts_and_all_of_it(self):
        lines = [(b'stdout', b'%05d' % i + b'x' * 200) for i in range(4000)]
        self._write_log(UUID, *lines)
        there = node.ThroughGate(gate_permit.seal(
            {'uuid': UUID, 'may': ['read'], 'offset': 0}))
        self.addCleanup(there.close)
        first = there.read_records()
        self.assertLess(len(first), 4000)
        got = list(first)
        for _again in range(100):
            more = there.read_records()
            if not more:
                break
            got += more
        self.assertEqual([text + b'\n' for _s, text in lines],
                         [text for _s, text in got])

    def test_a_marked_log_is_read_from_where_it_was_marked(self):
        self._write_log(UUID, (b'stdout', b'old'))
        offset = os.stat(logfiles.current(self.logs, UUID)).st_size
        self._write_log(UUID, (b'stdout', b'new'), (b'stderr', b'err'))
        there = node.ThroughGate({
            'uuid': UUID, 'offset': offset, 'stdout': 1, 'stderr': 0,
            'mark': gate_permit.mark_log(UUID, offset, True, False)})
        self.addCleanup(there.close)
        self.assertEqual([(b'stdout', b'new\n')], there.read_records())
        self.assertIsNone(there.look())

    def test_a_mark_fits_where_a_logs_url_is_kept(self):
        from zun.websocket import log_follow
        url = log_follow.url(UUID, 10 ** 12, permit=gate_permit.mark_log(
            UUID, 10 ** 12))
        self.assertLess(len(url), 200)
        self.assertEqual(gate_permit.mark_log(UUID, 10 ** 12),
                         log_follow.permit_of(url))
        self.assertEqual((UUID, 10 ** 12, True, True),
                         log_follow.parse(url))

    def test_the_size_left_for_its_terminal_is_read(self):
        sizes.tell(sizes.root(self.logs), UUID, 40, 120)
        there = node.ThroughGate(gate_permit.seal(
            {'may': ['size'], 'size_key': UUID}))
        self.addCleanup(there.close)
        self.assertEqual((40, 120), there.size())

    def test_a_size_mark_reads_the_size_of_its_terminal(self):
        """`docker attach` to a terminal that already runs.

        Its session is the one whose address is kept in a column: no
        room for a sealed permit, so the proxy -- which cannot read the
        size where zun-compute leaves it -- never sized the terminal.
        """
        sizes.tell(sizes.root(self.logs), UUID, 33, 111)
        there = node.ThroughGate({'kind': 'size', 'uuid': UUID,
                                  'mark': gate_permit.mark_size(UUID)})
        self.addCleanup(there.close)
        self.assertEqual((33, 111), there.size())

    def test_a_size_mark_is_for_nothing_else(self):
        self._write_log(UUID, (b'stdout', b'not for this'))
        there = node.ThroughGate({'kind': 'size', 'uuid': UUID,
                                  'mark': gate_permit.mark_size(UUID)})
        self.addCleanup(there.close)
        self.assertEqual([], there.read_records())
        self.assertIsNone(there.look())
        self.assertIsNone(there.join())
        self.assertEqual([], self.runtime.asked)

    def test_a_size_mark_moved_to_another_terminal_or_use(self):
        mark = gate_permit.mark_size(UUID)
        self.assertRaises(node.Unreachable, node.ThroughGate,
                          {'kind': 'size', 'uuid': OTHER, 'mark': mark})
        # Nor is it a mark to read a log by.
        self.assertRaises(node.Unreachable, node.ThroughGate, {
            'uuid': UUID, 'offset': 0, 'stdout': 1, 'stderr': 1,
            'mark': mark})
        self.assertRaises(node.Unreachable, node.ThroughGate, {
            'kind': 'size', 'uuid': UUID,
            'mark': gate_permit.mark_log(UUID, 0)})

    def test_a_size_mark_that_is_old(self):
        CONF.set_override('exec_token_ttl', 1, group='websocket_proxy')
        mark = gate_permit.mark_size(UUID)
        time.sleep(2.1)
        self.assertRaises(node.Unreachable, node.ThroughGate,
                          {'kind': 'size', 'uuid': UUID, 'mark': mark})


class TestHowOftenTheRecordIsAskedFor(GateCase):
    """A session looks several times a second for as long as it lasts.

    Each look read the container's record anew, and forty-eight sessions
    of one node took a whole processor for it. What the record is read
    for is the runtime's name of the container, which is the same for as
    long as that container runs.
    """

    def _there(self):
        there = node.ThroughGate(gate_permit.seal(
            {'uuid': UUID, 'may': ['look', 'join']}))
        self.addCleanup(there.close)
        return there

    def test_once_for_a_container_that_runs(self):
        there = self._there()

        for _again in range(5):
            self.assertEqual(('cri-1', 1, 3), there.look())

        self.assertEqual([UUID], self.found)
        self.assertEqual([('status', 'cri-1')] * 5, self.runtime.asked)

    def test_again_once_it_no_longer_runs(self):
        there = self._there()
        there.look()
        self.runtime.states['cri-1'] = 2

        self.assertEqual(('cri-1', 2, 3), there.look())

        self.assertEqual([UUID, UUID], self.found)

    def test_one_started_anew_is_the_one_looked_at(self):
        """Under another name of the runtime's: the old one has ended."""
        there = self._there()
        there.look()
        self.runtime.states['cri-1'] = 2
        self.records[UUID] = _Record('cri-2')

        self.assertEqual(('cri-2', 1, 3), there.look())
        self.assertEqual(('cri-2', 1, 3), there.look())

        self.assertEqual([UUID, UUID], self.found)
        self.assertEqual(('status', 'cri-2'), self.runtime.asked[-1])

    def test_one_the_runtime_forgot_is_asked_for_again(self):
        there = self._there()
        there.look()
        self.runtime.forgotten.add('cri-1')
        self.records[UUID] = _Record('cri-2')

        self.assertEqual(('cri-2', 1, 3), there.look())

    def test_one_removed_is_gone(self):
        there = self._there()
        there.look()
        self.runtime.forgotten.add('cri-1')
        del self.records[UUID]

        self.assertIsNone(there.look())

    def test_a_stream_is_joined_under_the_name_it_runs_by(self):
        there = self._there()
        there.look()
        self.runtime.states['cri-1'] = 2
        self.records[UUID] = _Record('cri-2')

        there.join()

        self.assertEqual('cri-2', self.runtime.asked[-1][1])


class TestWhatIsRefused(GateCase):

    def test_a_permit_made_with_another_key(self):
        from cryptography import fernet
        forged = fernet.Fernet(fernet.Fernet.generate_key()).encrypt(
            jsonutils.dump_as_bytes(
                {'uuid': UUID, 'may': ['look']})).decode('ascii')
        self.assertRaises(node.Unreachable, node.ThroughGate, forged)
        self.assertEqual([], self.runtime.asked)

    def test_a_permit_that_is_old(self):
        CONF.set_override('exec_token_ttl', 1, group='websocket_proxy')
        permit = gate_permit.seal({'uuid': UUID, 'may': ['look']})
        time.sleep(2.1)
        self.assertRaises(node.Unreachable, node.ThroughGate, permit)

    def test_a_mark_moved_to_another_log_or_place(self):
        self._write_log(UUID, (b'stdout', b'yours'))
        self._write_log(OTHER, (b'stdout', b'not yours'))
        mark = gate_permit.mark_log(UUID, 5, True, False)
        for said in ({'uuid': OTHER, 'offset': 5, 'stdout': 1, 'stderr': 0},
                     {'uuid': UUID, 'offset': 0, 'stdout': 1, 'stderr': 0},
                     {'uuid': UUID, 'offset': 5, 'stdout': 1, 'stderr': 1}):
            self.assertRaises(node.Unreachable, node.ThroughGate,
                              dict(said, mark=mark))

    def test_a_mark_that_is_old(self):
        CONF.set_override('exec_token_ttl', 1, group='websocket_proxy')
        mark = gate_permit.mark_log(UUID, 0)
        time.sleep(2.1)
        self.assertRaises(node.Unreachable, node.ThroughGate, {
            'uuid': UUID, 'offset': 0, 'stdout': 1, 'stderr': 1,
            'mark': mark})

    def test_no_permit_at_all(self):
        peer, answers = self._raw()
        said = self._say(peer, answers, {'do': 'look'})
        self.assertIn('refused', said)
        self.assertEqual(b'', answers.readline())
        self.assertEqual([], self.runtime.asked)

    def test_what_the_permit_does_not_allow(self):
        self._write_log(UUID, (b'stdout', b'one'))
        there = node.ThroughGate(gate_permit.seal(
            {'uuid': UUID, 'may': ['read'], 'offset': 0}))
        self.addCleanup(there.close)
        self.assertIsNone(there.look())
        self.assertIsNone(there.join())
        self.assertIsNone(there.size())
        self.assertEqual([], self.runtime.asked)

    def test_another_container_named_in_the_request(self):
        """Nothing a request says moves the session off its container."""
        self.records[OTHER] = _Record(container_id='cri-2')
        self._write_log(OTHER, (b'stdout', b'not yours'))
        self._write_log(UUID, (b'stdout', b'yours'))
        peer, answers = self._raw()
        self.assertEqual({'ok': True}, self._say(peer, answers, {
            'permit': gate_permit.seal(
                {'uuid': UUID, 'may': ['look', 'join', 'read'],
                 'offset': 0})}))
        for verb in ('look', 'join', 'read'):
            said = self._say(peer, answers, {
                'do': verb, 'uuid': OTHER, 'container_id': 'cri-2',
                'path': logfiles.current(self.logs, OTHER),
                'size_key': OTHER, 'offset': 0})
            self.assertNotIn(b'not yours', jsonutils.dump_as_bytes(said))
        self.assertNotIn('cri-2', [asked[1] for asked in self.runtime.asked])

    def test_a_key_for_a_size_that_is_not_one(self):
        there = node.ThroughGate(gate_permit.seal(
            {'may': ['size'], 'size_key': '../../etc/passwd'}))
        self.addCleanup(there.close)
        self.assertIsNone(there.size())

    def test_a_uuid_that_is_not_one(self):
        os.makedirs(os.path.join(self.dir, 'elsewhere'))
        with open(os.path.join(self.dir, 'elsewhere', '0.log'), 'wb') as out:
            out.write(b'2026-12-26T00:00:00.0Z stdout F secret\n')
        permit = gate_permit.seal(
            {'uuid': '../elsewhere', 'may': ['read'], 'offset': 0})
        self.assertRaises(node.Unreachable, node.ThroughGate, permit)

    def test_a_request_that_is_not_one_ends_the_session(self):
        peer, answers = self._raw()
        self._say(peer, answers, {'permit': gate_permit.seal(
            {'uuid': UUID, 'may': ['look']})})
        peer.sendall(b'not json\n')
        self.assertEqual(b'', answers.readline())

    def test_a_request_without_an_end_is_not_kept(self):
        peer, answers = self._raw()
        try:
            peer.sendall(b'x' * (gate.MAX_LINE * 4))
        except OSError:
            pass
        self.assertIn(answers.readline()[:10], (b'', b'{"refused"'))

    def test_a_container_the_node_does_not_have(self):
        there = node.ThroughGate(gate_permit.seal(
            {'uuid': OTHER, 'may': ['look', 'join']}))
        self.addCleanup(there.close)
        self.assertIsNone(there.look())
        self.assertIsNone(there.join())
        self.assertEqual([], self.runtime.asked)


class TestTheSocketAndTheKey(GateCase):

    def test_the_key_is_roots_alone(self):
        gate_permit.seal({'uuid': UUID, 'may': ['look']})
        mode = stat.S_IMODE(os.stat(
            CONF.websocket_proxy.gate_key_file).st_mode)
        self.assertEqual(0o600, mode)

    def test_the_socket_is_for_its_owner_and_group(self):
        mode = stat.S_IMODE(os.stat(
            CONF.websocket_proxy.gate_socket).st_mode)
        self.assertEqual(0o660, mode)

    def test_no_key_file_named_means_no_permit(self):
        CONF.set_override('gate_key_file', '', group='websocket_proxy')
        self.assertIsNone(gate_permit.seal({'uuid': UUID, 'may': ['look']}))

    def test_a_gate_that_is_not_there(self):
        self.server.shutdown()
        self.server.server_close()
        self.assertFalse(os.path.exists(CONF.websocket_proxy.gate_socket))
        permit = gate_permit.seal({'uuid': UUID, 'may': ['look']})
        self.assertRaises(node.Unreachable, node.ThroughGate, permit)
