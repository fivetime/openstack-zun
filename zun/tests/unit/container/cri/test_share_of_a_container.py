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

"""A container of its own mounts a share in its virtual machine, or not."""

from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.container.cri import driver as cri_driver
from zun.container.docker import driver as docker_driver
from zun.tests import base


class ShareOfAContainerTest(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.nfs = mock.Mock()
        self.nfs.is_node_mounted.return_value = False
        p = mock.patch.object(cri_driver.CriDriver, '_get_volume_driver',
                              return_value=self.nfs)
        p.start()
        self.addCleanup(p.stop)
        self.config(storage_network='net-s',
                    guest_volume_runtimes=['kata-qemu'], group='volume')
        self.volmap = mock.Mock(volume_provider='nfs')

    def _container(self, runtime, kind=consts.TYPE_CONTAINER):
        return mock.Mock(runtime=runtime, container_type=kind)

    def test_under_a_runtime_with_a_vm_the_vm_mounts_it(self):
        self.driver.attach_volume(mock.Mock(), self.volmap,
                                  container=self._container('kata-qemu'))

        self.nfs.attach.assert_called_once_with(mock.ANY, self.volmap,
                                                in_guest=True)

    def test_under_a_runtime_without_one_it_is_refused(self):
        self.assertRaises(
            exception.VolumeNotPrepared, self.driver.attach_volume,
            mock.Mock(), self.volmap, container=self._container('runc'))
        self.nfs.attach.assert_not_called()

    def test_a_host_with_no_storage_network_refuses_it(self):
        self.config(storage_network=None, group='volume')
        self.assertRaises(
            exception.VolumeNotPrepared, self.driver.attach_volume,
            mock.Mock(), self.volmap, container=self._container('kata-qemu'))

    def test_a_capsule_on_its_own_node_is_as_it_was(self):
        self.driver.attach_volume(
            mock.Mock(), self.volmap,
            container=self._container('runc', consts.TYPE_CAPSULE))

        self.nfs.attach.assert_called_once_with(mock.ANY, self.volmap)

    def test_the_host_tells_under_which_runtimes_it_can(self):
        self.config(container_runtime='runc')
        self.assertEqual(
            {'share_volume_runtimes': 'kata-qemu',
             'share_volume_default': 'false'},
            self.driver._share_volume_labels(['kata-qemu', 'runc']))
        self.config(container_runtime='kata-qemu')
        self.assertEqual(
            'true', self.driver._share_volume_labels(
                ['kata-qemu'])['share_volume_default'])

    def test_a_host_with_no_storage_network_tells_of_none(self):
        self.config(storage_network=None, group='volume')
        self.assertEqual(
            {'share_volume_runtimes': '', 'share_volume_default': 'false'},
            self.driver._share_volume_labels(['kata-qemu']))


class DockerRefusesAShareTest(base.TestCase):

    def test_a_container_of_the_docker_driver_is_refused_a_share(self):
        driver = docker_driver.DockerDriver.__new__(
            docker_driver.DockerDriver)
        self.assertRaises(
            exception.VolumeNotPrepared, driver.attach_volume, mock.Mock(),
            mock.Mock(volume_provider='nfs'),
            container=mock.Mock(container_type=consts.TYPE_CONTAINER))
