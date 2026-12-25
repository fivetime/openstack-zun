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

"""A followed container is being followed by the time the client is told so.

A daemon does not replay: the stream carries what is written after the
daemon has joined it, and the daemon joins when it takes the proxy's
connection. A client that follows a container and then starts it -- every
`run` in the foreground -- takes the proxy's answer as the moment it may
start. Answered before the daemon was dialled, the start and the join raced,
and a command that wrote one line and exited lost it about one time in
fifty.
"""

from unittest import mock

from websockify import websockifyserver

from zun.common import exception
from zun.db import api as dbapi
from zun.tests.unit.websocket import test_console_token as keys
from zun.websocket import console_token
from zun.websocket import websocketclient
from zun.websocket import websocketproxy

UUID = keys.UUID
DAEMON = ('wss://10.0.0.1:2376/containers/abc/attach/ws'
          '?logs=0&stream=1&stdin=0&stdout=1&stderr=1')


class _Container(object):
    uuid = UUID
    websocket_token = 'bare'
    logs_token = 'bare-logs'
    logs_url = DAEMON
    exec_instances = []


class TestFollowedBeforeItIsAnswered(keys._Keys, keys.base.TestCase):

    def setUp(self):
        super(TestFollowedBeforeItIsAnswered, self).setUp()
        cls = websocketproxy.ZunProxyRequestHandlerBase
        self.handler = mock.Mock(headers={'Host': 'proxy'})
        self.handler._claim = lambda *a: cls._claim(self.handler, *a)
        self.handler._follow = lambda *a: cls._follow(self.handler, *a)
        self.container = _Container()
        self.handler._find_container.return_value = self.container
        p = mock.patch.object(dbapi, 'consume_console_token',
                              return_value=True)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(websocketclient.WebSocketClient, 'connect',
                              autospec=True)
        self.connect = p.start()
        self.addCleanup(p.stop)

    def _validate(self, kind='logs', token='bare-logs', query='&stream=logs'):
        self.handler.path = '/?token=%s&uuid=%s%s' % (
            console_token.wrap(kind, UUID, token), UUID, query)
        cls = websocketproxy.ZunProxyRequestHandlerBase
        return cls.validate_connection(self.handler)

    def test_the_daemon_is_dialled_before_the_upgrade(self):
        self._validate()

        self.assertEqual(1, self.connect.call_count)
        self.assertIsInstance(self.handler.followed[0],
                              websocketclient.WebSocketClient)
        self.handler.send_response.assert_not_called()

    def test_what_was_dialled_is_what_is_proxied(self):
        self._validate()
        dialled = self.handler.followed[0]
        dialled.ws = mock.Mock()
        self.handler.session = (self.container, 'bare-logs')

        websocketproxy.ZunProxyRequestHandlerBase._new_logs_client(
            self.handler, self.container, 'bare-logs', UUID)

        self.assertEqual(1, self.connect.call_count)
        self.handler.do_websocket_proxy.assert_called_once_with(dialled.ws)

    def test_a_daemon_that_cannot_be_reached_is_said_before_the_upgrade(self):
        self.connect.side_effect = exception.ConnectionFailed('refused')

        self.assertRaises(websockifyserver.WebSockifyServer.EClose,
                          self._validate)

        self.assertEqual(1, self.handler.send_response.call_count)

    def test_a_log_file_is_not_dialled(self):
        self.container.logs_url = 'file:///var/log/c/0.log?offset=0'
        with mock.patch.object(websocketproxy.log_follow, 'parse',
                               return_value=('f', 0, True, True)):
            self._validate()

        self.connect.assert_not_called()
        self.assertEqual((None,), self.handler.followed)

    def test_an_attach_session_is_not_dialled_here(self):
        self._validate(kind='attach', token='bare', query='')

        self.connect.assert_not_called()


class TestADaemonThatNeverAnswers(keys.base.TestCase):
    """The client is waiting on this dial, so it cannot wait for ever."""

    @mock.patch.object(websocketclient.websocket, 'create_connection')
    def test_the_dial_gives_up_and_the_stream_does_not(self, create):
        client = websocketclient.WebSocketClient(host_url='ws://node/x')

        client.connect(timeout=45)

        self.assertEqual(45, create.call_args.kwargs['timeout'])
        create.return_value.settimeout.assert_called_once_with(None)

    @mock.patch.object(websocketclient.websocket, 'create_connection')
    def test_one_that_gave_up_is_a_failed_connection(self, create):
        create.side_effect = (
            websocketclient.websocket.WebSocketTimeoutException)
        client = websocketclient.WebSocketClient(host_url='ws://node/x')

        self.assertRaises(exception.ConnectionFailed, client.connect,
                          timeout=45)

    @mock.patch.object(websocketclient.WebSocketClient, 'connect',
                       autospec=True)
    def test_following_dials_with_a_limit(self, connect):
        handler = mock.Mock()
        container = _Container()

        websocketproxy.ZunProxyRequestHandlerBase._follow(handler, container)

        self.assertEqual(websocketproxy.FOLLOW_DIAL_SECONDS,
                         connect.call_args.kwargs['timeout'])


class TestABareTokenIsFollowedFirstToo(keys.base.TestCase):
    """Without signing keys the order is the same: joined, then answered."""

    def setUp(self):
        super(TestABareTokenIsFollowedFirstToo, self).setUp()
        self.config(token_verify_key=None, group='websocket_proxy')
        cls = websocketproxy.ZunProxyRequestHandler
        self.handler = cls.__new__(cls)
        self.handler.server = mock.Mock(token_plugin=None)
        self.handler.headers = {'Host': 'proxy'}
        self.container = _Container()
        self.handler._find_container = mock.Mock(
            return_value=self.container)
        self.handler._verify_origin = mock.Mock()
        p = mock.patch.object(websocketclient.WebSocketClient, 'connect',
                              autospec=True)
        self.connect = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(websocketproxy.ZunProxyRequestHandlerBase,
                              '_own_hub')
        self.own_hub = p.start()
        self.addCleanup(p.stop)

    def _validate(self, token='bare-logs', query='&stream=logs'):
        self.handler.path = '/?token=%s&uuid=%s%s' % (token, UUID, query)
        self.handler.validate_connection()

    def test_the_daemon_is_dialled_before_the_upgrade(self):
        self._validate()

        self.assertEqual(1, self.connect.call_count)
        self.assertIsInstance(self.handler.followed[0],
                              websocketclient.WebSocketClient)
        self.assertEqual(1, self.own_hub.call_count)

    def test_a_token_the_row_does_not_hold_dials_nothing(self):
        self._validate(token='a-guess')

        self.connect.assert_not_called()
        self.assertIsNone(self.handler.followed)

    def test_an_attach_session_reads_nothing_before_the_upgrade(self):
        self._validate(token='bare', query='')

        self.handler._find_container.assert_not_called()
        self.connect.assert_not_called()

    def test_a_daemon_that_cannot_be_reached_is_said_before_the_upgrade(self):
        self.connect.side_effect = exception.ConnectionFailed('refused')
        self.handler.send_response = mock.Mock()
        self.handler.send_header = mock.Mock()
        self.handler.end_headers = mock.Mock()
        self.handler.wfile = mock.Mock()

        self.assertRaises(websockifyserver.WebSockifyServer.EClose,
                          self._validate)

        self.handler.send_response.assert_called_once_with(400)

    def test_the_hub_is_not_changed_under_what_was_dialled(self):
        self._validate()
        self.handler._new_logs_client = mock.Mock()

        self.handler.new_websocket_client()

        self.assertEqual(1, self.own_hub.call_count)
        self.handler._new_logs_client.assert_called_once_with(
            self.container, 'bare-logs', UUID)
