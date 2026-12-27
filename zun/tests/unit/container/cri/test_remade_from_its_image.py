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

"""A container that is started again runs the image it was made of.

The runtime does not start an exited container, so the driver makes it
again. docker starts what is there: no registry is asked, and a tag that
has moved on, or is gone, changes nothing for a container made before.
"""

from unittest import mock

import grpc
from oslo_utils import uuidutils

from zun.common import exception
from zun.container.cri import driver as cri_driver
from zun import objects
from zun.tests import base

IMAGE = 'sha256:' + 'a' * 64
SIZE = 9 << 30


class _Unavailable(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNAVAILABLE


class RemadeFromItsImageTest(base.TestCase):

    def setUp(self):
        super(RemadeFromItsImageTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.driver.runtime_stub.ListContainers.return_value.containers = [
            mock.Mock(image_ref=IMAGE, metadata=mock.Mock(attempt=0))]
        self.driver.runtime_stub.CreateContainer.return_value = mock.Mock(
            container_id='new-id')
        self.driver.image_stub = mock.Mock()
        self.driver.image_stub.ImageStatus.return_value.image.id = IMAGE
        self.container = objects.Container(
            uuid=uuidutils.generate_uuid(), container_id='old-id',
            name='c', image='repo/app:1',
            runtime='kata', disk=10, status_reason=None)
        self.configs = []
        self.pull = self._stub('_pull_image', return_value='pulled')
        self._stub('_sandbox_of', return_value='sandbox-1')
        self._stub('_create_pod_sandbox', side_effect=self._new_sandbox)
        self._stub('_networks_on_record', return_value=[])
        self._stub('_sandbox_attempt', return_value=0)
        self._stub('_stop_if_abandoned')
        self._stub('_get_sandbox_config', return_value=None)
        self._stub('_get_container_config', side_effect=self._config)
        self._stub('_check_the_plugin_saw')
        self._stub('_remove_container')
        self._stub('_remove_sandbox')
        self._stub('_writable_layer_of', return_value=('/old.img', SIZE))
        self._stub('_carry_writable_layer', return_value=True)
        for target in ('zun.objects.VolumeMapping.list_by_container',
                       'zun.objects.Container.save'):
            patcher = mock.patch(target, return_value=[])
            patcher.start()
            self.addCleanup(patcher.stop)

    def _stub(self, name, **kwargs):
        patcher = mock.patch.object(self.driver, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _new_sandbox(self, context, container, networks, **kwargs):
        container.container_id = 'sandbox-2'

    def _config(self, context, capsule, container, volumes, **kwargs):
        self.configs.append(kwargs)

    def _each_way(self):
        for way in (self.driver._restart_exited,
                    self.driver._move_to_a_new_sandbox,
                    self.driver._create_again_with_volumes):
            self.container.container_id = 'old-id'
            del self.configs[:]
            self.pull.reset_mock()
            way({}, self.container)
            yield self.configs[0]

    def test_the_registry_is_not_asked(self):
        self.pull.side_effect = exception.ImageNotFound(image='repo/app:1')

        for config in self._each_way():
            self.assertEqual(IMAGE, config['image'])
            self.pull.assert_not_called()

    def test_its_disk_is_as_large_as_it_was(self):
        """Or what it wrote could not be carried over."""
        for config in self._each_way():
            self.assertEqual(SIZE, config['disk_size'])

    def test_an_image_the_node_no_longer_has_is_pulled(self):
        self.driver.image_stub.ImageStatus.return_value.image.id = ''

        for config in self._each_way():
            self.assertEqual('pulled', config['image'])
            self.assertEqual(SIZE, config['disk_size'])

    def test_what_cannot_be_read_is_as_for_a_new_one(self):
        self.driver.image_stub.ImageStatus.side_effect = _Unavailable()
        self.driver._writable_layer_of.side_effect = _Unavailable()

        for config in self._each_way():
            self.assertEqual('pulled', config['image'])
            self.assertIsNone(config['disk_size'])

    def test_a_new_one_is_pulled(self):
        self.container.container_id = 'sandbox-1'

        self.driver._create_container({}, self.container, self.container, {},
                                      start=False)

        self.pull.assert_called_once()
        self.assertEqual('pulled', self.configs[0]['image'])
        self.assertIsNone(self.configs[0]['disk_size'])

    def test_the_size_is_what_the_snapshotter_is_told(self):
        self._stub('node_support_disk_quota', return_value=True)

        self.assertEqual(
            {cri_driver.MAX_SIZE_LABEL: str(SIZE)},
            self.driver._snapshot_annotations(self.container, SIZE))
