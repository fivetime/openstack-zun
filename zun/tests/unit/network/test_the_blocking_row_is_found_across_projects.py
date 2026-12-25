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

"""The row that blocks a docker network belongs to whoever came first.

A docker network on a node is shared by every project that lands there,
and the database allows one row per Neutron network and host.  When a
second project's create is refused by that row, the driver looks the row
up to see whether the network is already there.  The lookup goes through
the real project filter here, not a mocked list: an administrator's
context that does not ask for all projects is narrowed to rows without an
owner, which finds nothing.
"""

from unittest import mock

from zun.common import exception
import zun.conf
from zun.network import kuryr_network
from zun.tests.unit.db import base
from zun.tests.unit.db import utils

CONF = zun.conf.CONF


class TestTheBlockingRowIsFoundAcrossProjects(base.DbTestCase):

    def setUp(self):
        super(TestTheBlockingRowIsFoundAcrossProjects, self).setUp()
        self.api = kuryr_network.KuryrNetwork()
        self.api.init(self.context, mock.Mock())

    def test_a_network_another_project_created_is_taken_as_it_is(self):
        row = utils.create_test_network(
            context=self.context, project_id='the-first-project',
            user_id='the-first-user', neutron_net_id='net-1',
            host=CONF.host, network_id='docker-net-id', name='net-1')
        self.api.docker.networks.return_value = [{'Id': 'docker-net-id'}]
        second = mock.Mock(neutron_net_id='net-1')
        second.name = 'net-1'
        second.create.side_effect = exception.NetworkAlreadyExists(
            field='neutron_net_id', value='net-1')

        found = self.api._create_network_attempt(second, {}, {})

        self.assertIsNotNone(found)
        self.assertEqual(row.uuid, found.uuid)
