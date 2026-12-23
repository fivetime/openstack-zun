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

"""A session asked for does not take away one asked for a moment before.

A container held one token for its log stream and one for attach. Two
`logs -f` opened within a tenth of a second each had a token written,
the second over the first before the first was used, and one follower
was refused. Seen from two clients on one container, eight times of
eight.
"""

from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.compute import manager
from zun.db import api as dbapi
from zun.objects import container as container_obj
from zun.tests.unit.container import fake_driver
from zun.tests.unit.db import base as db_base
from zun.tests.unit.db import utils
from zun.websocket import console_token
from zun.websocket import websocketproxy

UUID = 'c0c0c0c0-0000-4000-8000-000000000001'


class TestHeld(db_base.DbTestCase):

    def _container(self, **kwargs):
        kwargs.setdefault('logs_token', None)
        kwargs.setdefault('websocket_token', None)
        return utils.create_test_container(context=self.context, uuid=UUID,
                                           **kwargs)

    def test_two_followers_each_have_a_token_that_works(self):
        self._container()
        dbapi.hold_console_token(self.context, UUID, 'logs', 'one')
        dbapi.hold_console_token(self.context, UUID, 'logs', 'two')

        self.assertTrue(dbapi.consume_console_token(
            self.context, UUID, 'logs', 'one'))
        self.assertTrue(dbapi.consume_console_token(
            self.context, UUID, 'logs', 'two'))

    def test_each_is_still_good_once(self):
        self._container()
        dbapi.hold_console_token(self.context, UUID, 'logs', 'one')
        dbapi.hold_console_token(self.context, UUID, 'logs', 'two')

        self.assertTrue(dbapi.consume_console_token(
            self.context, UUID, 'logs', 'one'))
        self.assertFalse(dbapi.consume_console_token(
            self.context, UUID, 'logs', 'one'))
        self.assertTrue(dbapi.consume_console_token(
            self.context, UUID, 'logs', 'two'))
        self.assertFalse(dbapi.consume_console_token(
            self.context, UUID, 'logs', 'two'))

    def test_two_attached_as_well(self):
        self._container()
        dbapi.hold_console_token(self.context, UUID, 'attach', 'one')
        dbapi.hold_console_token(self.context, UUID, 'attach', 'two')

        self.assertTrue(dbapi.consume_console_token(
            self.context, UUID, 'attach', 'one'))
        self.assertTrue(dbapi.consume_console_token(
            self.context, UUID, 'attach', 'two'))

    def test_a_logs_token_does_not_attach(self):
        self._container()
        dbapi.hold_console_token(self.context, UUID, 'logs', 'one')

        self.assertFalse(dbapi.consume_console_token(
            self.context, UUID, 'attach', 'one'))

    def test_part_of_a_token_is_not_a_token(self):
        self._container()
        dbapi.hold_console_token(self.context, UUID, 'logs', 'one-and-more')
        dbapi.hold_console_token(self.context, UUID, 'logs', 'two')

        for guess in ('one', 'one-and-more two', ' ', '', 'more two'):
            self.assertFalse(dbapi.consume_console_token(
                self.context, UUID, 'logs', guess), guess)

    def test_tokens_nobody_came_for_do_not_pile_up(self):
        """The row keeps the newest few; the oldest stop being any good."""
        self._container()
        issued = ['t%02d' % n for n in range(dbapi.CONSOLE_TOKENS_HELD + 2)]
        for token in issued:
            dbapi.hold_console_token(self.context, UUID, 'logs', token)

        self.assertFalse(dbapi.consume_console_token(
            self.context, UUID, 'logs', issued[0]))
        self.assertFalse(dbapi.consume_console_token(
            self.context, UUID, 'logs', issued[1]))
        for token in issued[2:]:
            self.assertTrue(dbapi.consume_console_token(
                self.context, UUID, 'logs', token), token)

    def test_what_is_held_fits_the_column(self):
        self._container()
        for _n in range(dbapi.CONSOLE_TOKENS_HELD + 3):
            dbapi.hold_console_token(
                self.context, UUID, 'logs',
                'c0c0c0c0-0000-4000-8000-00000000%04d' % _n)

        row = dbapi.get_container_by_uuid(
            self.context, consts.TYPE_CONTAINER, UUID)
        self.assertLessEqual(len(row.logs_token), 255)

    def test_a_token_written_before_this_is_still_good(self):
        """A row an older zun-compute wrote holds one bare token."""
        self._container(logs_token='written-before')

        self.assertTrue(dbapi.consume_console_token(
            self.context, UUID, 'logs', 'written-before'))

    def test_the_row_is_empty_again_when_all_are_used(self):
        self._container()
        dbapi.hold_console_token(self.context, UUID, 'logs', 'one')
        dbapi.consume_console_token(self.context, UUID, 'logs', 'one')

        row = dbapi.get_container_by_uuid(
            self.context, consts.TYPE_CONTAINER, UUID)
        self.assertIsNone(row.logs_token)

    def test_no_container_no_token(self):
        self.assertRaises(exception.ContainerNotFound,
                          dbapi.hold_console_token,
                          self.context, UUID, 'logs', 'one')


class TestIssued(db_base.DbTestCase):
    """zun-compute adds a token; it does not write the row's over."""

    def setUp(self):
        super(TestIssued, self).setUp()
        utils.create_test_container(context=self.context, uuid=UUID,
                                    logs_token=None, websocket_token=None)
        for target in ('zun.scheduler.client.report.SchedulerReportClient',
                       'zun.volume.at_start.waiting_of'):
            patcher = mock.patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.config(container_driver='fake', capsule_driver='fake')
        self.manager = manager.Manager()

    def _container(self):
        return container_obj.Container.get_by_uuid(self.context, UUID)

    @mock.patch.object(fake_driver.FakeDriver, 'get_logs_url',
                       return_value='ws://node/logs')
    def test_two_followers_asked_for_from_two_reads_of_the_row(self, _url):
        # Each request has its own copy of the container, read before
        # the other's token was written: what `save()` of a field did
        # to the first of them.
        first, second = self._container(), self._container()

        one = self.manager.container_logs_url(self.context, first,
                                              True, True)['token']
        two = self.manager.container_logs_url(self.context, second,
                                              True, True)['token']

        self.assertNotEqual(one, two)
        self.assertTrue(dbapi.consume_console_token(
            self.context, UUID, 'logs', one))
        self.assertTrue(dbapi.consume_console_token(
            self.context, UUID, 'logs', two))

    @mock.patch.object(fake_driver.FakeDriver, 'get_websocket_url',
                       return_value='ws://node/attach')
    def test_two_attached_from_two_reads_of_the_row(self, _url):
        first, second = self._container(), self._container()

        one = self.manager.container_attach(self.context, first)['token']
        two = self.manager.container_attach(self.context, second)['token']

        self.assertTrue(dbapi.consume_console_token(
            self.context, UUID, 'attach', one))
        self.assertTrue(dbapi.consume_console_token(
            self.context, UUID, 'attach', two))


class _Container(object):
    uuid = UUID
    logs_url = 'ws://node/logs'
    websocket_url = 'ws://node/attach'
    logs_token = 'one two'
    websocket_token = 'three four'


class TestAdmitted(db_base.DbTestCase):
    """The proxy takes any token the row holds, and no part of one."""

    def test_held_reads_a_row(self):
        self.assertEqual(['one', 'two'], console_token.held('one two'))
        self.assertEqual(['one'], console_token.held('one'))
        self.assertEqual([], console_token.held(None))
        self.assertEqual([], console_token.held(''))

    def _follow(self, token):
        handler = mock.Mock()
        return websocketproxy.ZunProxyRequestHandlerBase._new_logs_client(
            handler, _Container(), token, UUID)

    @mock.patch.object(websocketproxy, 'WebSocketClient')
    def test_either_follower_is_let_in(self, _client):
        self._follow('one')
        self._follow('two')

    def test_the_row_as_it_is_written_is_not_a_token(self):
        for guess in ('one two', 'on', '', None, 'three'):
            self.assertRaises(exception.InvalidWebsocketToken,
                              self._follow, guess)

    def _attach(self, token):
        handler = mock.Mock()
        return websocketproxy.ZunProxyRequestHandlerBase \
            ._new_websocket_client(handler, _Container(), token, UUID)

    @mock.patch.object(websocketproxy, 'unframed_for', return_value=False)
    @mock.patch.object(websocketproxy, 'WebSocketClient')
    def test_either_attached_is_let_in(self, _client, _unframed):
        self._attach('three')
        self._attach('four')

    def test_a_follower_is_not_attached(self):
        for guess in ('one', 'three four', None):
            self.assertRaises(exception.InvalidWebsocketToken,
                              self._attach, guess)
