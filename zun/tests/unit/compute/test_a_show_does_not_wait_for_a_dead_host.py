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

"""Asking after one container does not wait a minute for a host that died.

A show asks the container's host for what the runtime says now. A host is
asked for as long as its service is not yet counted as down, which is
minutes after it died; in those the question went unanswered for the whole
rpc_response_timeout and the request then failed, where a list, which reads
the records, answered at once (production, 2027-01-02: a host crashed, and
for two minutes every look at one of its containers timed out).
"""

from unittest import mock

import oslo_messaging as messaging

from zun.common import exception
from zun.compute import rpcapi
import zun.conf
from zun import objects
from zun.tests import base
from zun.tests.unit.db import utils

CONF = zun.conf.CONF


class TestAShowDoesNotWaitForADeadHost(base.TestCase):

    def setUp(self):
        super().setUp()
        self.api = rpcapi.API(context=self.context)
        self.container = objects.Container(
            self.context, **utils.get_test_container(host='node1'))
        up = mock.patch.object(
            objects.ZunService, 'list_by_binary',
            return_value=[mock.Mock(host='node1')])
        up.start()
        self.addCleanup(up.stop)
        alive = mock.patch.object(rpcapi.servicegroup.ServiceGroup,
                                  'service_is_up', return_value=True)
        alive.start()
        self.addCleanup(alive.stop)

    def _show(self, answer):
        with mock.patch.object(self.api, '_client') as client:
            client.prepare.return_value.call.side_effect = answer
            try:
                return self.api.container_show(self.context,
                                               self.container), client
            except Exception as e:
                return e, client

    def test_the_host_is_given_its_own_short_time(self):
        CONF.set_override('show_rpc_timeout', 7, group='compute')

        shown, client = self._show([self.container])

        self.assertIs(self.container, shown)
        client.prepare.assert_called_once_with(server='node1', timeout=7)

    def test_one_that_does_not_answer_is_one_that_is_not_up(self):
        # Which whoever asked already answers from the record.
        failed, _ = self._show(messaging.MessagingTimeout())

        self.assertIsInstance(failed, exception.ContainerHostNotUp)
        self.assertIn('did not answer', str(failed))
