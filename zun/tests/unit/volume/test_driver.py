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

from unittest import mock

from oslo_serialization import jsonutils
from oslo_utils import uuidutils

from zun.common import exception
from zun.common import utils
import zun.conf
from zun.tests import base
from zun.volume import driver


CONF = zun.conf.CONF


class CinderVolumeDriverTestCase(base.TestCase):

    def setUp(self):
        super(CinderVolumeDriverTestCase, self).setUp()
        self.fake_uuid = uuidutils.generate_uuid()
        self.fake_volume_id = 'fake-volume-id'
        self.fake_devpath = '/fake-path'
        self.fake_mountpoint = '/fake-mountpoint'
        self.fake_container_path = '/fake-container-path'
        self.fake_conn_info = {
            'data': {'device_path': self.fake_devpath},
        }
        self.volmap = mock.MagicMock()
        self.volmap.volume.uuid = self.fake_uuid
        self.volmap.volume_provider = 'cinder'
        self.volmap.volume_id = self.fake_volume_id
        self.volmap.container_path = self.fake_container_path
        self.volmap.connection_info = jsonutils.dumps(self.fake_conn_info)

    @mock.patch('zun.common.mount.do_mount')
    @mock.patch('oslo_utils.fileutils.ensure_tree')
    @mock.patch('zun.common.mount.get_mountpoint')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_attach(self, mock_cinder_workflow_cls, mock_get_mountpoint,
                    mock_ensure_tree, mock_do_mount):
        mock_cinder_workflow = mock.MagicMock()
        mock_cinder_workflow_cls.return_value = mock_cinder_workflow
        mock_cinder_workflow.attach_volume.return_value = self.fake_devpath
        mock_get_mountpoint.return_value = self.fake_mountpoint

        volume_driver = driver.Cinder()
        self.volmap.connection_info = None
        volume_driver.attach(self.context, self.volmap)

        mock_cinder_workflow.attach_volume.assert_called_once_with(self.volmap)
        mock_get_mountpoint.assert_called_once_with(self.fake_uuid)
        mock_do_mount.assert_called_once_with(
            self.fake_devpath, self.fake_mountpoint, CONF.volume.fstype)
        mock_cinder_workflow.detach_volume.assert_not_called()

    @mock.patch('zun.common.mount.do_mount')
    @mock.patch('oslo_utils.fileutils.ensure_tree')
    @mock.patch('zun.common.mount.get_mountpoint')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_attach_unknown_provider(self, mock_cinder_workflow_cls,
                                     mock_get_mountpoint, mock_ensure_tree,
                                     mock_do_mount):
        volume_driver = driver.Cinder()
        self.volmap.volume_provider = 'unknown'
        self.assertRaises(exception.ZunException,
                          volume_driver.attach, self.context, self.volmap)

    @mock.patch('zun.common.mount.do_mount')
    @mock.patch('oslo_utils.fileutils.ensure_tree')
    @mock.patch('zun.common.mount.get_mountpoint')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_attach_fail_attach(self, mock_cinder_workflow_cls,
                                mock_get_mountpoint, mock_ensure_tree,
                                mock_do_mount):
        mock_cinder_workflow = mock.MagicMock()
        mock_cinder_workflow_cls.return_value = mock_cinder_workflow
        mock_cinder_workflow.attach_volume.side_effect = \
            exception.ZunException()
        mock_get_mountpoint.return_value = self.fake_mountpoint

        volume_driver = driver.Cinder()
        self.volmap.connection_info = None
        self.assertRaises(exception.ZunException,
                          volume_driver.attach, self.context, self.volmap)

        mock_cinder_workflow.attach_volume.assert_called_once_with(self.volmap)
        mock_get_mountpoint.assert_not_called()
        mock_do_mount.assert_not_called()
        mock_cinder_workflow.detach_volume.assert_not_called()

    @mock.patch('zun.common.mount.do_mount')
    @mock.patch('oslo_utils.fileutils.ensure_tree')
    @mock.patch('zun.common.mount.get_mountpoint')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_attach_fail_mount(self, mock_cinder_workflow_cls,
                               mock_get_mountpoint, mock_ensure_tree,
                               mock_do_mount):
        mock_cinder_workflow = mock.MagicMock()
        mock_cinder_workflow_cls.return_value = mock_cinder_workflow
        mock_cinder_workflow.attach_volume.return_value = self.fake_devpath
        mock_get_mountpoint.return_value = self.fake_mountpoint
        mock_do_mount.side_effect = exception.ZunException()

        volume_driver = driver.Cinder()
        self.volmap.connection_info = None
        self.assertRaises(exception.ZunException,
                          volume_driver.attach, self.context, self.volmap)

        mock_cinder_workflow.attach_volume.assert_called_once_with(self.volmap)
        mock_get_mountpoint.assert_called_once_with(self.fake_uuid)
        mock_do_mount.assert_called_once_with(
            self.fake_devpath, self.fake_mountpoint, CONF.volume.fstype)
        mock_cinder_workflow.detach_volume.assert_called_once_with(
            self.context, self.volmap)

    @mock.patch('zun.common.mount.do_mount')
    @mock.patch('oslo_utils.fileutils.ensure_tree')
    @mock.patch('zun.common.mount.get_mountpoint')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_attach_fail_mount_and_detach(self, mock_cinder_workflow_cls,
                                          mock_get_mountpoint,
                                          mock_ensure_tree,
                                          mock_do_mount):
        class TestException1(Exception):
            pass

        class TestException2(Exception):
            pass

        mock_cinder_workflow = mock.MagicMock()
        mock_cinder_workflow_cls.return_value = mock_cinder_workflow
        mock_cinder_workflow.attach_volume.return_value = self.fake_devpath
        mock_get_mountpoint.return_value = self.fake_mountpoint
        mock_do_mount.side_effect = TestException1()
        mock_cinder_workflow.detach_volume.side_effect = TestException2()

        volume_driver = driver.Cinder()
        self.volmap.connection_info = None
        self.assertRaises(TestException1,
                          volume_driver.attach, self.context, self.volmap)

        mock_cinder_workflow.attach_volume.assert_called_once_with(self.volmap)
        mock_get_mountpoint.assert_called_once_with(self.fake_uuid)
        mock_do_mount.assert_called_once_with(
            self.fake_devpath, self.fake_mountpoint, CONF.volume.fstype)
        mock_cinder_workflow.detach_volume.assert_called_once_with(
            self.context, self.volmap)

    @mock.patch('zun.volume.passthrough.wait_released')
    @mock.patch('os.path.exists', return_value=True)
    @mock.patch('shutil.rmtree')
    @mock.patch('zun.common.mount.do_unmount')
    @mock.patch('zun.common.mount.get_mountpoint')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_detach(self, mock_cinder_workflow_cls, mock_get_mountpoint,
                    mock_do_unmount, mock_rmtree, mock_exists,
                    mock_wait_released):
        mock_cinder_workflow = mock.MagicMock()
        mock_cinder_workflow_cls.return_value = mock_cinder_workflow
        mock_get_mountpoint.return_value = self.fake_mountpoint

        volume_driver = driver.Cinder()
        volume_driver.detach(self.context, self.volmap)
        mock_cinder_workflow.detach_volume.\
            assert_called_once_with(self.context, self.volmap)
        mock_get_mountpoint.assert_called_once_with(self.fake_uuid)
        mock_do_unmount.assert_called_once_with(self.fake_mountpoint)
        mock_rmtree.assert_any_call(self.fake_mountpoint)
        mock_wait_released.assert_called_once_with(
            self.fake_devpath, CONF.volume.block_passthrough_release_timeout)

    @mock.patch('zun.common.mount.get_mountpoint')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_bind_mount(self, mock_cinder_workflow_cls, mock_get_mountpoint):
        mock_cinder_workflow = mock.MagicMock()
        mock_cinder_workflow_cls.return_value = mock_cinder_workflow
        mock_get_mountpoint.return_value = self.fake_mountpoint

        volume_driver = driver.Cinder()
        source, destination = volume_driver.bind_mount(
            self.context, self.volmap)

        self.assertEqual(self.fake_mountpoint, source)
        self.assertEqual(self.fake_container_path, destination)
        mock_get_mountpoint.assert_called_once_with(self.fake_uuid)

    @mock.patch('zun.common.mount.get_mountpoint')
    @mock.patch('zun.common.mount.Mounter.read_mounts')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_delete(self, mock_cinder_workflow_cls, mock_read_mounts,
                    mock_get_mountpoint):
        mock_cinder_workflow = mock.MagicMock()
        mock_cinder_workflow_cls.return_value = mock_cinder_workflow
        mock_cinder_workflow.delete_volume.return_value = self.fake_volume_id
        mock_get_mountpoint.return_value = self.fake_mountpoint

        volume_driver = driver.Cinder()
        volume_driver.delete(self.context, self.volmap)

        mock_cinder_workflow.delete_volume.assert_called_once_with(self.volmap)

    @mock.patch('zun.volume.passthrough.register')
    @mock.patch('zun.volume.passthrough.format_if_blank')
    @mock.patch('zun.volume.passthrough.block_device',
                return_value='/dev/rbd3')
    @mock.patch('zun.common.mount.do_mount')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_passthrough_attach_never_mounts_on_the_node(
            self, mock_cinder_workflow_cls, mock_do_mount, mock_block_device,
            mock_format, mock_register):
        mock_cinder_workflow = mock_cinder_workflow_cls.return_value
        mock_cinder_workflow.attach_volume.return_value = self.fake_devpath
        self.volmap.connection_info = None
        self.volmap.auto_remove = True
        self.volmap.read_only = False

        driver.Cinder().attach(self.context, self.volmap,
                               block_passthrough=True)

        mock_do_mount.assert_not_called()
        mock_format.assert_called_once_with('/dev/rbd3', CONF.volume.fstype)
        mock_register.assert_called_once_with(
            self.fake_uuid, self.volmap.cinder_volume_id, self.fake_devpath,
            False, CONF.volume.fstype, qos={})
        mock_cinder_workflow.detach_volume.assert_not_called()

    @mock.patch('zun.volume.passthrough.register')
    @mock.patch('zun.volume.passthrough.format_if_blank')
    @mock.patch('zun.volume.passthrough.block_device',
                return_value='/dev/rbd3')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_passthrough_formats_a_blank_volume_the_tenant_brought(
            self, mock_cinder_workflow_cls, mock_block_device, mock_format,
            mock_register):
        # As the node mount does: a new volume attached by its ID is
        # usable. format_if_blank leaves anything with a signature alone.
        mock_cinder_workflow = mock_cinder_workflow_cls.return_value
        mock_cinder_workflow.attach_volume.return_value = self.fake_devpath
        self.volmap.connection_info = None
        self.volmap.auto_remove = False

        driver.Cinder().attach(self.context, self.volmap,
                               block_passthrough=True)

        mock_format.assert_called_once_with('/dev/rbd3',
                                            CONF.volume.fstype)
        mock_register.assert_called_once()

    @mock.patch('zun.volume.passthrough.register')
    @mock.patch('zun.volume.passthrough.format_if_blank')
    @mock.patch('zun.volume.passthrough.block_device',
                return_value='/dev/rbd3')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_passthrough_reattach_neither_probes_nor_formats(
            self, mock_cinder_workflow_cls, mock_block_device, mock_format,
            mock_register):
        mock_cinder_workflow = mock_cinder_workflow_cls.return_value
        mock_cinder_workflow._connect_volume.return_value = {
            'path': self.fake_devpath}
        self.volmap.auto_remove = True      # made by Zun, attached before

        driver.Cinder().attach(self.context, self.volmap,
                               block_passthrough=True)

        mock_cinder_workflow.attach_volume.assert_not_called()
        mock_format.assert_not_called()
        mock_register.assert_called_once()

    @mock.patch('zun.volume.passthrough.unregister')
    @mock.patch('zun.volume.passthrough.register',
                side_effect=exception.VolumeNotPrepared('no'))
    @mock.patch('zun.volume.passthrough.format_if_blank')
    @mock.patch('zun.volume.passthrough.block_device',
                return_value='/dev/rbd3')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_passthrough_failure_unregisters_and_detaches(
            self, mock_cinder_workflow_cls, mock_block_device, mock_format,
            mock_register, mock_unregister):
        mock_cinder_workflow = mock_cinder_workflow_cls.return_value
        mock_cinder_workflow.attach_volume.return_value = self.fake_devpath
        self.volmap.connection_info = None
        self.volmap.auto_remove = False

        self.assertRaises(exception.VolumeNotPrepared,
                          driver.Cinder().attach, self.context, self.volmap,
                          block_passthrough=True)

        mock_unregister.assert_called_once_with(self.fake_uuid)
        mock_cinder_workflow.detach_volume.assert_called_once_with(
            self.context, self.volmap)

    @mock.patch('zun.volume.passthrough.register', return_value='/src')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_prepare_passthrough_connects_and_registers_again(
            self, mock_cinder_workflow_cls, mock_register):
        mock_cinder_workflow = mock_cinder_workflow_cls.return_value
        mock_cinder_workflow._connect_volume.return_value = {
            'path': '/dev/rbd/pool/volume-x'}
        self.volmap.read_only = True

        self.assertEqual('/src', driver.Cinder().prepare_passthrough(
            self.context, self.volmap))

        mock_register.assert_called_once_with(
            self.fake_uuid, self.volmap.cinder_volume_id,
            '/dev/rbd/pool/volume-x', True, CONF.volume.fstype, qos={})
        mock_cinder_workflow.detach_volume.assert_not_called()

    @mock.patch('zun.volume.passthrough.register', return_value='/src')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_prepare_passthrough_limits_the_device_as_cinder_says(
            self, mock_cinder_workflow_cls, mock_register):
        mock_cinder_workflow = mock_cinder_workflow_cls.return_value
        mock_cinder_workflow._connect_volume.return_value = {
            'path': '/dev/rbd/pool/volume-x'}
        info = jsonutils.loads(self.volmap.connection_info)
        info['data']['qos_specs'] = {'total_bytes_sec': '1048576'}
        self.volmap.connection_info = jsonutils.dumps(info)
        self.volmap.read_only = False

        driver.Cinder().prepare_passthrough(self.context, self.volmap)

        self.assertEqual(
            {'io.katacontainers.volume.qos.total_bytes_sec': '1048576'},
            mock_register.call_args.kwargs['qos'])

    @mock.patch('zun.volume.passthrough.register')
    @mock.patch('zun.volume.passthrough.format_if_blank')
    @mock.patch('zun.volume.passthrough.block_device',
                return_value='/dev/rbd3')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_passthrough_attach_limits_the_device_as_cinder_says(
            self, mock_cinder_workflow_cls, mock_block_device, mock_format,
            mock_register):
        mock_cinder_workflow = mock_cinder_workflow_cls.return_value
        volmap = self.volmap

        def attach(vm):
            vm.connection_info = jsonutils.dumps({
                'data': {'device_path': self.fake_devpath,
                         'qos_specs': {'write_iops_sec': '200'}}})
            return self.fake_devpath
        mock_cinder_workflow.attach_volume.side_effect = attach
        volmap.connection_info = None
        volmap.auto_remove = True

        driver.Cinder().attach(self.context, volmap, block_passthrough=True)

        self.assertEqual(
            {'io.katacontainers.volume.qos.write_iops_sec': '200'},
            mock_register.call_args.kwargs['qos'])

    @mock.patch('zun.common.mount.get_mountpoint')
    def test_a_volume_with_a_mount_point_was_mounted_on_the_node(
            self, mock_get_mountpoint):
        mock_get_mountpoint.return_value = self.fake_mountpoint
        with mock.patch('os.path.isdir', return_value=True):
            self.assertTrue(driver.Cinder().is_node_mounted(
                self.context, self.volmap))
        with mock.patch('os.path.isdir', return_value=False):
            self.assertFalse(driver.Cinder().is_node_mounted(
                self.context, self.volmap))
        mock_get_mountpoint.assert_called_with(self.fake_uuid)

    def test_prepare_passthrough_of_a_volume_never_connected_fails(self):
        self.volmap.connection_info = None
        self.assertRaises(exception.VolumeNotPrepared,
                          driver.Cinder().prepare_passthrough,
                          self.context, self.volmap)

    @mock.patch('zun.volume.passthrough.unregister')
    @mock.patch('zun.volume.passthrough.wait_released',
                side_effect=exception.ZunException('still open'))
    @mock.patch('os.path.exists', return_value=True)
    @mock.patch('zun.common.mount.do_unmount')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_a_device_still_open_is_not_disconnected(
            self, mock_cinder_workflow_cls, mock_do_unmount, mock_exists,
            mock_wait_released, mock_unregister):
        mock_cinder_workflow = mock_cinder_workflow_cls.return_value
        with mock.patch('shutil.rmtree'):
            self.assertRaises(exception.ZunException,
                              driver.Cinder().detach, self.context,
                              self.volmap)

        mock_unregister.assert_not_called()
        mock_cinder_workflow.detach_volume.assert_not_called()

    @mock.patch('zun.volume.passthrough.unregister')
    @mock.patch('zun.volume.passthrough.wait_released')
    @mock.patch('zun.common.mount.do_unmount')
    @mock.patch('zun.volume.cinder_workflow.CinderWorkflow')
    def test_detach_of_a_passed_through_volume(
            self, mock_cinder_workflow_cls, mock_do_unmount,
            mock_wait_released, mock_unregister):
        mock_cinder_workflow = mock_cinder_workflow_cls.return_value
        order = mock.Mock()
        order.attach_mock(mock_wait_released, 'wait_released')
        order.attach_mock(mock_unregister, 'unregister')
        order.attach_mock(mock_cinder_workflow.detach_volume, 'detach')
        real = {self.fake_devpath: True}
        with mock.patch('os.path.exists',
                        side_effect=lambda p: real.get(p, False)), \
                mock.patch('shutil.rmtree') as mock_rmtree:
            driver.Cinder().detach(self.context, self.volmap)

        # No mount point was ever made for it, so none is removed.
        mock_rmtree.assert_not_called()
        self.assertEqual(['wait_released', 'unregister', 'detach'],
                         [c[0] for c in order.mock_calls])


class LocalVolumeDriverTestCase(base.TestCase):

    def setUp(self):
        super(LocalVolumeDriverTestCase, self).setUp()
        self.fake_uuid = uuidutils.generate_uuid()
        self.fake_mountpoint = '/fake-mountpoint'
        self.fake_container_path = '/fake-container-path'
        self.fake_contents = 'fake-contents'
        self.volmap = mock.MagicMock()
        self.volmap.volume.uuid = self.fake_uuid
        self.volmap.volume_provider = 'local'
        self.volmap.container_path = self.fake_container_path
        self.volmap.contents = self.fake_contents

    @mock.patch('oslo_utils.fileutils.ensure_tree')
    @mock.patch('zun.common.mount.get_mountpoint')
    def test_attach(self, mock_get_mountpoint, mock_ensure_tree):
        mock_get_mountpoint.return_value = self.fake_mountpoint
        volume_driver = driver.Local()

        with mock.patch('zun.volume.driver.open', mock.mock_open()
                        ) as mock_open:
            volume_driver.attach(self.context, self.volmap)

        expected_file_path = self.fake_mountpoint + '/' + self.fake_uuid
        mock_open.assert_called_once_with(expected_file_path, 'wb')
        mock_open().write.assert_called_once_with(
            utils.decode_file_data(self.fake_contents))
        mock_get_mountpoint.assert_called_once_with(self.fake_uuid)

    @mock.patch('shutil.rmtree')
    @mock.patch('zun.common.mount.get_mountpoint')
    def test_detach(self, mock_get_mountpoint, mock_rmtree):
        mock_get_mountpoint.return_value = self.fake_mountpoint
        volume_driver = driver.Local()
        volume_driver.detach(self.context, self.volmap)

        mock_get_mountpoint.assert_called_once_with(self.fake_uuid)
        mock_rmtree.assert_called_once_with(self.fake_mountpoint)

    @mock.patch('zun.common.mount.get_mountpoint')
    def test_bind_mount(self, mock_get_mountpoint):
        mock_get_mountpoint.return_value = self.fake_mountpoint
        volume_driver = driver.Local()
        source, destination = volume_driver.bind_mount(
            self.context, self.volmap)

        expected_file_path = self.fake_mountpoint + '/' + self.fake_uuid
        self.assertEqual(expected_file_path, source)
        self.assertEqual(self.fake_container_path, destination)
        mock_get_mountpoint.assert_called_once_with(self.fake_uuid)
