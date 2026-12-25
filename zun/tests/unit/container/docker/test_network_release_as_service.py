#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
#    implied. See the License for the specific language governing
#    permissions and limitations under the License.

"""What nothing uses is decided as the service, not as the tenant.

A docker network is this node's, and its address pool the cloud's. As the
tenant whose container was deleted, the rows of other projects on a shared
network were left out, so that the last container of one project took the
pool from under the others; and a tenant whose trust was gone by then got
401 from neutron, which left the wrapper of a deleted network to the sweep.
"""

from unittest import mock

from oslo_utils import uuidutils

from zun.common import context as zun_context
from zun.container.docker import driver as docker_driver
from zun import objects
from zun.tests.unit.db import base as db_base
from zun.tests.unit.db import utils as db_utils


class TestReleasedAsTheService(db_base.DbTestCase):

    def setUp(self):
        super(TestReleasedAsTheService, self).setUp()
        self.driver = docker_driver.DockerDriver.__new__(
            docker_driver.DockerDriver)
        self.docker = mock.Mock()
        self.docker.containers.return_value = []
        self.docker.inspect_network.return_value = {'Containers': {}}
        self.tenant = zun_context.RequestContext(
            user_id='user-a', project_id='project-a', is_admin=False)
        p = mock.patch.object(docker_driver.neutron, 'NeutronAPI')
        self.neutron = p.start()
        self.addCleanup(p.stop)

    def _row(self, project, host):
        db_utils.create_test_network(
            context=self.context, uuid=uuidutils.generate_uuid(),
            name='net-1', neutron_net_id='net-1', network_id='d-1', host=host,
            project_id=project, user_id='user-of-%s' % project)

    def _release(self):
        self.driver._release_networks_left_unused(
            self.tenant, self.docker, ['net-1'])

    def _rows(self):
        return objects.ZunNetwork.list(
            zun_context.get_admin_context(all_projects=True),
            filters={'neutron_net_id': 'net-1'})

    def test_a_shared_network_another_project_uses_elsewhere_is_kept(self):
        self._row('project-a', docker_driver.CONF.host)
        self._row('project-b', 'another-host')

        self._release()

        self.docker.remove_network.assert_not_called()
        self.assertEqual(2, len(self._rows()))

    def test_the_row_another_project_made_here_goes_with_the_network(self):
        self._row('project-b', docker_driver.CONF.host)

        self._release()

        self.docker.remove_network.assert_called_once_with('net-1')
        self.assertEqual([], self._rows())

    def test_neutron_is_asked_as_the_service(self):
        self._row('project-a', docker_driver.CONF.host)

        self._release()

        context = self.neutron.call_args[0][0]
        self.assertTrue(context.is_admin)
        self.assertIsNone(context.project_id)
