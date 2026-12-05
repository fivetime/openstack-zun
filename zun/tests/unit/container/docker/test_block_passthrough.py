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

"""Cinder volumes of a Kata container go to its VM as block devices."""

from unittest import mock

from zun.container.docker import driver
from zun import objects
from zun.tests import base


def _volmap(provider='cinder', read_only=False, path='/data'):
    volmap = mock.Mock()
    volmap.volume_provider = provider
    volmap.read_only = read_only
    volmap.container_path = path
    return volmap


class TestBlockPassthrough(base.TestCase):

    def setUp(self):
        super(TestBlockPassthrough, self).setUp()
        self.driver = driver.DockerDriver.__new__(driver.DockerDriver)
        self.config(block_passthrough_runtimes=['kata-qemu'], group='volume')
        self.mock_runtime = self.useFixture_runtime('kata-qemu')
        self.volume_driver = mock.Mock()
        self.volume_driver.is_node_mounted.return_value = False
        patcher = mock.patch.object(driver.DockerDriver, '_get_volume_driver',
                                    return_value=self.volume_driver)
        self.addCleanup(patcher.stop)
        patcher.start()

    def useFixture_runtime(self, runtime):
        patcher = mock.patch.object(driver.DockerDriver, '_runtime_of',
                                    return_value=runtime)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _container(self, cls=objects.Container):
        return cls(self.context, uuid='c-uuid')

    def test_a_cinder_volume_of_a_kata_container_is_passed_through(self):
        self.assertTrue(self.driver.uses_block_passthrough(
            self._container(), _volmap()))

    def test_a_runtime_not_listed_keeps_the_node_mount(self):
        self.mock_runtime.return_value = 'runc'
        self.assertFalse(self.driver.uses_block_passthrough(
            self._container(), _volmap()))

    def test_nothing_is_passed_through_by_default(self):
        self.config(block_passthrough_runtimes=[], group='volume')
        self.assertFalse(self.driver.uses_block_passthrough(
            self._container(), _volmap()))

    def test_only_cinder_volumes_are_passed_through(self):
        self.assertFalse(self.driver.uses_block_passthrough(
            self._container(), _volmap(provider='local')))

    def test_a_volume_already_mounted_on_the_node_stays_there(self):
        # Attached before passthrough was turned on: plugging it into the VM
        # while the node has it mounted would corrupt it.
        self.volume_driver.is_node_mounted.return_value = True
        self.assertFalse(self.driver.uses_block_passthrough(
            self._container(), _volmap()))

    def test_capsule_members_keep_the_node_mount(self):
        for cls in (objects.CapsuleContainer, objects.CapsuleInitContainer):
            self.assertFalse(self.driver.uses_block_passthrough(
                self._container(cls), _volmap()))

    def test_a_passed_through_volume_is_a_mount_not_a_bind(self):
        # A bind source that is missing dockerd makes, empty; a mount
        # source it refuses -- which is what keeps a volume not connected
        # again after a reboot from becoming an empty shared directory.
        self.volume_driver.passthrough_source.side_effect = ['/run/a',
                                                             '/run/b']
        mounts = self.driver._passthrough_mounts(
            self.context, [_volmap(path='/a'),
                           _volmap(read_only=True, path='/b')])

        self.assertEqual(
            [{'Target': '/a', 'Source': '/run/a', 'Type': 'bind',
              'ReadOnly': False},
             {'Target': '/b', 'Source': '/run/b', 'Type': 'bind',
              'ReadOnly': True}],
            [{k: m[k] for k in ('Target', 'Source', 'Type', 'ReadOnly')}
             for m in mounts])

    @mock.patch('zun.objects.VolumeMapping.list_by_container')
    def test_every_start_registers_the_volumes_again(self, mock_list):
        passed, local = _volmap(), _volmap(provider='local')
        mock_list.return_value = [passed, local]
        self.driver._prepare_passthrough_volumes(self.context,
                                                 self._container())

        self.volume_driver.prepare_passthrough.assert_called_once_with(
            mock.ANY, passed)

    @mock.patch('zun.objects.VolumeMapping.list_by_container')
    def test_a_container_of_another_runtime_is_not_looked_at(self,
                                                             mock_list):
        self.mock_runtime.return_value = 'runc'
        self.driver._prepare_passthrough_volumes(self.context,
                                                 self._container())
        mock_list.assert_not_called()

    @mock.patch('zun.container.docker.utils.docker_client')
    def test_start_registers_before_dockerd_starts_it(self, mock_client):
        order = mock.Mock()
        docker = mock_client.return_value.__enter__.return_value
        order.attach_mock(docker.start, 'docker_start')
        container = self._container()
        container.container_id = 'cid'
        with mock.patch.object(
                driver.DockerDriver, '_prepare_passthrough_volumes',
                side_effect=RuntimeError('volume not there')) as prepare:
            order.attach_mock(prepare, 'prepare')
            self.assertRaises(RuntimeError, self.driver.start,
                              self.context, container)

        self.assertEqual(['prepare'], [c[0] for c in order.mock_calls])
