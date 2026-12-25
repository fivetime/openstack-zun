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

"""What a container wrote before it ended reaches whoever followed it.

The proxy reads from the runtime in one turn of its loop and writes to
the client in the next.  A container that writes a line and exits has
its line read in one turn and its end waiting by the next -- and the
select this service runs under names one ready descriptor a call, not
all of them.  Named the runtime's, the turn found the end and the
session was over with the line still queued: `docker run image echo hi`
printed nothing and exited 0, once in seventy or so (production,
2026-12-24).
"""

from unittest import mock

import websocket

from zun.tests import base
from zun.websocket import websocketproxy


class Closed(Exception):
    def __init__(self, code, reason):
        super(Closed, self).__init__(reason)


class Handler(websocketproxy.ZunProxyRequestHandlerBase):
    """The loop as it is, on a client that records what it is sent."""

    CClose = Closed

    def __init__(self):
        self.request = mock.Mock(name='client')
        self.server = mock.Mock(heartbeat=None)
        self.sent = []
        self.send_parts = []

    def send_frames(self, bufs=None):
        self.sent.extend(bufs or [])
        return 0

    def msg(self, *args, **kwargs):
        pass


class Runtime(object):
    """A stream that gives what it is told to, then what ends it."""

    def __init__(self, *gives):
        self.gives = list(gives)

    def recv(self):
        given = self.gives.pop(0)
        if isinstance(given, Exception):
            raise given
        return given


def one_at_a_time(runtime):
    """A select that names one descriptor a call, the runtime's first.

    Which is what the green one does: it returns on the first listener
    the hub calls, whatever else is ready.
    """
    def select(readers, writers, errors, timeout=None):
        if runtime in readers and runtime.gives:
            return [runtime], [], []
        return [], list(writers), []
    return select


class TestTheLastOfTheOutputIsSent(base.TestCase):

    def _run(self, runtime):
        handler = Handler()
        with mock.patch.object(websocketproxy.select, 'select',
                               one_at_a_time(runtime)):
            self.assertRaises(Closed, handler.do_websocket_proxy, runtime)
        return handler

    def test_a_line_followed_at_once_by_the_end(self):
        handler = self._run(Runtime(b'hi\n', b''))

        self.assertEqual([b'hi\n'], handler.sent)

    def test_a_runtime_that_hangs_up_without_saying_so(self):
        """Ended, as far as the client is concerned: with a close.

        A daemon closes the connection when the container exits, with no
        close frame first.  Passed on as the exception it is read as,
        the client was dropped the same way, with the line unsent.
        """
        handler = self._run(Runtime(
            b'hi\n', websocket.WebSocketConnectionClosedException('lost')))

        self.assertEqual([b'hi\n'], handler.sent)

    def test_what_went_before_is_not_sent_twice(self):
        handler = self._run(Runtime(b'one\n', b'two\n', b''))

        self.assertEqual(b'one\ntwo\n', b''.join(handler.sent))

    def test_what_was_read_and_what_was_handed_on_are_counted(self):
        """The two numbers a lost line is looked for by, hop by hop."""
        handler = self._run(Runtime(b'one\n', b'two\n', b''))

        self.assertEqual((8, 8), (handler._read, handler._handed_on))
