# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""A log longer than one message of the broker still arrives.

The node read 25 MB in seconds, the broker refused the answer, and the API
waited out its two minutes for a reply that was never to come.
"""

import json
import os
from unittest import mock

from oslo_serialization import jsonutils

from zun.common import exception
from zun.compute import in_parts
from zun.compute import manager
from zun.compute import rpcapi
from zun.tests import base

BROKER_MAX = 16 * 1024 * 1024


def _on_the_wire(answer):
    # As oslo.messaging sends it: JSON in a string of JSON.
    return len(json.dumps({'oslo.message': jsonutils.dumps(
        {'result': answer})}))


class TestInParts(base.TestCase):

    def setUp(self):
        super(TestInParts, self).setUp()
        self.held = in_parts.Held()

    def _sent(self, result):
        """What reaches the API, every message of it measured."""
        first = self.held.give(result)
        sizes = [_on_the_wire(first)]

        def more(token, number):
            part = self.held.more(token, number)
            sizes.append(_on_the_wire(part))
            return part
        got = in_parts.taken(first, more)
        self.assertLess(max(sizes), BROKER_MAX)
        return got, len(sizes)

    def test_a_short_one_is_answered_as_it_always_was(self):
        self.assertEqual([['stdout', 'hi\n']],
                         self.held.give([['stdout', b'hi\n']]))
        self.assertEqual('hi\n', self.held.give(b'hi\n'))
        self.assertEqual([], self.held.give([]))
        self.assertEqual('', self.held.give(b''))

    def test_one_that_fits_is_answered_as_it_always_was(self):
        text = 'a line of an ordinary log\n' * 300000

        self.assertEqual(text, self.held.give(text.encode()))

    def test_what_is_not_text_is_still_answered(self):
        self.assertEqual([['stdout', 'a\ufffdb\n']],
                         self.held.give([['stdout', b'a\xffb\n']]))
        self.assertEqual('a\ufffdb\n', self.held.give(b'a\xffb\n'))

    def test_a_long_one_arrives_whole(self):
        text = ''.join('%08d a line of a long log\n' % i
                       for i in range(1000000))

        got, messages = self._sent([['stdout', text.encode()],
                                    ['stderr', b'last\n']])

        self.assertEqual([['stdout', text], ['stderr', 'last\n']], got)
        self.assertEqual(1, messages)

    def test_what_does_not_compress_comes_in_several(self):
        text = os.urandom(16 * 1024 * 1024).hex()

        got, messages = self._sent(text.encode())

        self.assertEqual(text, got)
        self.assertEqual(2, messages)
        self.assertEqual({}, self.held._kept)

    def test_it_is_the_size_on_the_wire_that_counts(self):
        # Three bytes each, and seven once escaped and escaped again.
        text = '日' * (4 * 1024 * 1024)

        got, _messages = self._sent(text.encode())

        self.assertEqual(text, got)

    def test_what_nobody_came_for_is_let_go(self):
        text = os.urandom(16 * 1024 * 1024).hex().encode()
        with mock.patch.object(in_parts.time, 'monotonic') as now:
            now.return_value = 1000
            token = self.held.give(text)['token']
            now.return_value = 1000 + in_parts.KEPT_FOR + 1
            self.held.give(b'')

            self.assertRaises(exception.Conflict, self.held.more, token, 1)
        self.assertEqual({}, self.held._kept)

    def test_not_more_is_kept_than_there_is_room_for(self):
        text = os.urandom(16 * 1024 * 1024).hex().encode()
        with mock.patch.object(in_parts, 'KEPT_MAX', 30 * 1024 * 1024):
            token = self.held.give(text)['token']

            self.assertRaises(exception.Conflict, self.held.give, text)
            self.assertTrue(self.held.more(token, 1))


class TestTheLogsGoThatWay(base.TestCase):

    def test_from_the_node_to_the_api(self):
        text = '%s\n' % ('x' * 99) * 200000
        node = mock.Mock(spec=manager.Manager)
        node._long_answers = in_parts.Held()
        node._get_driver.return_value.show_logs.side_effect = (
            lambda *_a, apart=False, **_k:
            [['stdout', text.encode()]] if apart else text.encode())
        container = mock.Mock(host='h', uuid='u')

        def call(_self, _host, method, **kwargs):
            answer = getattr(manager.Manager, method)(
                node, mock.sentinel.context, **kwargs)
            self.assertLess(_on_the_wire(answer), BROKER_MAX)
            return json.loads(jsonutils.dumps(answer))
        with mock.patch.object(rpcapi.API, '_call', autospec=True,
                               side_effect=call), \
                mock.patch.object(rpcapi.API, '__init__',
                                  return_value=None), \
                mock.patch.object(
                    rpcapi.objects.ZunService, 'list_by_binary',
                    return_value=[container]), \
                mock.patch.object(rpcapi.servicegroup, 'ServiceGroup'):
            api = rpcapi.API()
            for ask in (
                    lambda: api.container_logs(
                        None, container, True, True, False, 'all',
                        None),
                    lambda: api.container_logs_apart(
                        None, container, False, 'all', None)):
                got = ask()
                self.assertEqual(text, got if isinstance(got, str)
                                 else got[0][1])
