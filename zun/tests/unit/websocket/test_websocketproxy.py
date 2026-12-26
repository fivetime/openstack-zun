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

from unittest import mock

from zun.common import exception
from zun.tests import base
from zun.websocket import websocketproxy


class FakeContainer(object):
    def __init__(self, **kwargs):
        self.uuid = 'a-container'
        self.websocket_url = 'ws://node:2375/v1.44/containers/c/attach/ws'
        self.websocket_token = 'the-attach-token'
        self.logs_url = 'ws://node:2375/v1.44/containers/c/attach/ws?logs=0'
        self.logs_token = 'the-logs-token'
        self.__dict__.update(kwargs)


class TestFollowLogsSession(base.TestCase):
    """The proxy is the only thing that dials a container's stream.

    What it will dial is decided here rather than by the caller: a token it
    minted, against a url the compute node recorded. Nothing a client sends
    names an address.
    """

    def setUp(self):
        super(TestFollowLogsSession, self).setUp()
        # Not spec'd on the handler class: vmsg and the socket plumbing
        # come from websockify's base, which a unit test has no server to
        # give it. What is under test is the method itself.
        self.handler = mock.Mock()
        # A bare token, so nothing was dialled before the upgrade and the
        # method dials for itself, through the handler's own helper.
        self.handler.followed = None
        self.handler._follow = (
            lambda container:
            websocketproxy.ZunProxyRequestHandlerBase._follow(
                self.handler, container))

    def _follow(self, container, token):
        return websocketproxy.ZunProxyRequestHandlerBase._new_logs_client(
            self.handler, container, token, container.uuid)

    def test_a_wrong_token_is_refused(self):
        self.assertRaises(exception.InvalidWebsocketToken,
                          self._follow, FakeContainer(), 'not-the-token')

    def test_an_empty_token_is_refused(self):
        """An unset token on the container must not admit an unset one.

        A container nobody has asked to follow has no logs_token; comparing
        two absences would let anyone who omits the parameter through.
        """
        container = FakeContainer(logs_token=None)
        self.assertRaises(exception.InvalidWebsocketToken,
                          self._follow, container, None)

    def test_the_attach_token_does_not_open_the_logs_session(self):
        """Two sessions, two tokens, and neither stands in for the other."""
        container = FakeContainer()
        self.assertRaises(exception.InvalidWebsocketToken,
                          self._follow, container, container.websocket_token)

    @mock.patch.object(websocketproxy, 'WebSocketClient')
    def test_the_recorded_logs_url_is_what_gets_dialled(self, mock_client):
        container = FakeContainer()

        self._follow(container, 'the-logs-token')

        dialled = mock_client.call_args.kwargs['host_url']
        self.assertEqual(container.logs_url, dialled)

    @mock.patch.object(websocketproxy, 'WebSocketClient')
    def test_a_container_with_no_recorded_url_is_refused(self, mock_client):
        container = FakeContainer(logs_url=None)
        self.assertRaises(exception.InvalidWebsocketUrl,
                          self._follow, container, 'the-logs-token')
        mock_client.assert_not_called()

    @mock.patch.object(websocketproxy, 'WebSocketClient')
    def test_the_target_is_closed_when_the_stream_ends(self, mock_client):
        """Whoever stops reading, the connection to the node goes.

        The client is gone the moment the tenant presses ctrl-c, and a
        stream nobody reads still costs the compute node a connection.
        """
        container = FakeContainer()
        self.handler.do_websocket_proxy.side_effect = RuntimeError('gone')

        self.assertRaises(RuntimeError,
                          self._follow, container, 'the-logs-token')

        mock_client.return_value.ws.close.assert_called_once_with()


class TestHubPerConnection(base.TestCase):
    """Each connection's child gets an eventlet hub of its own -- under
    eventlet only; on native threads there is no hub to reopen.
    """

    def _connect(self, threading):
        handler = mock.Mock(path='/?token=t&uuid=u')
        handler._find_container.side_effect = RuntimeError('stop here')
        with mock.patch.object(websocketproxy.monkey_patch,
                               'concurrency_mode_threading',
                               return_value=threading), \
                mock.patch('eventlet.hubs.use_hub') as use_hub:
            self.assertRaises(
                RuntimeError,
                websocketproxy.ZunProxyRequestHandlerBase.new_websocket_client,
                handler)
        return use_hub

    def test_eventlet_reopens_the_hub(self):
        self._connect(threading=False).assert_called_once_with()

    def test_native_threads_leave_eventlet_alone(self):
        self._connect(threading=True).assert_not_called()


class TestPlainSessionOfARuntimeThatFrames(base.TestCase):
    """`docker attach` to a container of its own on a CRI node.

    The session is docker's: bytes, either way. The runtime's stream has a
    channel before each message, and was passed on as it was -- what was
    typed went to a channel named by its first letter and was dropped,
    and what was printed came with a byte in front.
    """

    def test_the_size_is_asked_of_the_node_where_there_is_a_mark(self):
        """The proxy cannot read where zun-compute leaves a size.

        With a gate deployed the file is not the proxy's to read, and a
        terminal attached to while it ran was never sized: full-screen
        programs drew for no rows and no columns.
        """
        there = mock.Mock()
        there.size.side_effect = [(33, 111), (33, 111), (40, 120)]
        with mock.patch.object(websocketproxy.node, 'reach',
                               return_value=there) as reach:
            unframed = websocketproxy.Unframed('k', '/nowhere', mark='m')
            first, again, news = (unframed.sized(), unframed.sized(),
                                  unframed.sized())
        reach.assert_called_once_with(
            permit={'kind': 'size', 'uuid': 'k', 'mark': 'm'}, size_key='k')
        self.assertEqual(websocketproxy.sizes.frame(33, 111), first)
        self.assertIsNone(again)
        self.assertEqual(websocketproxy.sizes.frame(40, 120), news)

    def test_a_node_that_cannot_be_asked_is_not_asked_again(self):
        with mock.patch.object(
                websocketproxy.node, 'reach',
                side_effect=websocketproxy.node.Unreachable('x')) as reach:
            unframed = websocketproxy.Unframed('k', '/nowhere', mark='m')
            self.assertIsNone(unframed.sized())
            self.assertIsNone(unframed.sized())
        reach.assert_called_once()

    def test_the_mark_comes_with_the_address_and_is_not_dialled(self):
        self.assertEqual(
            ('http://127.0.0.1:1/attach/t', 'abc.def'),
            websocketproxy.size_mark_of('http://127.0.0.1:1/attach/t'
                                        '#size=abc.def'))
        self.assertEqual(
            ('http://127.0.0.1:1/attach/t', None),
            websocketproxy.size_mark_of('http://127.0.0.1:1/attach/t'))
        self.assertEqual(('ws://h/x', None),
                         websocketproxy.size_mark_of('ws://h/x'))

    def test_what_is_typed_goes_to_stdin(self):
        unframed = websocketproxy.Unframed('k', '/nowhere')
        self.assertEqual(b'\x00ls\n', unframed.to_runtime(b'ls\n'))
        self.assertIsNone(unframed.to_runtime(b''))

    def test_what_is_printed_comes_bare_and_the_rest_not_at_all(self):
        unframed = websocketproxy.Unframed('k', '/nowhere')
        self.assertEqual(b'out', unframed.from_runtime(b'\x01out'))
        self.assertEqual(b'err', unframed.from_runtime(b'\x02err'))
        self.assertIsNone(unframed.from_runtime(b'\x01'))
        self.assertIsNone(unframed.from_runtime(b'\x03{"status":"x"}'))
        self.assertIsNone(unframed.from_runtime(b''))

    def test_a_size_set_from_outside_is_passed_on_once(self):
        import shutil
        import tempfile

        from zun.websocket import sizes
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        key = '6f1e2d3c-0000-4000-8000-aabbccddeeff'
        unframed = websocketproxy.Unframed(key, root)
        self.assertIsNone(unframed.sized())
        sizes.tell(sizes.root(root), key, 41, 133)
        self.assertEqual(sizes.frame(41, 133), unframed.sized())
        self.assertIsNone(unframed.sized())

    def test_only_a_container_of_its_own_on_such_a_runtime(self):
        from zun.common import consts
        own = mock.Mock(container_type=consts.TYPE_CONTAINER, uuid='u')
        member = mock.Mock(container_type=consts.TYPE_CAPSULE_CONTAINER,
                           uuid='u')
        self.assertIsNotNone(
            websocketproxy.unframed_for(own, 'http://127.0.0.1:1/attach/x'))
        # A capsule's client speaks the channels itself, as it always has.
        self.assertIsNone(
            websocketproxy.unframed_for(member, 'http://127.0.0.1:1/a/x'))
        # A docker daemon's session is bytes already.
        self.assertIsNone(
            websocketproxy.unframed_for(own, 'ws://127.0.0.1:2375/x'))
