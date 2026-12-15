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

"""Volumes registered with the Kata runtime as block devices."""

import json
import os
import tempfile
from unittest import mock

from zun.common import exception
import zun.conf
from zun.tests import base
from zun.volume import passthrough

CONF = zun.conf.CONF
VOL = 'ef14746c-5843-4c67-9ba1-d6cbafc0fb39'


class TestPassthrough(base.TestCase):

    def setUp(self):
        super(TestPassthrough, self).setUp()
        root = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(
            root, ignore_errors=True))
        self.kata = os.path.join(root, 'direct-volumes')
        self.sources = os.path.join(root, 'block-volumes')
        self.config(kata_direct_volumes_dir=self.kata,
                    block_passthrough_source_dir=self.sources,
                    group='volume')
        # As root on a filesystem that can do it the flag would be real,
        # and the temporary directory could not be removed.
        patcher = mock.patch.object(passthrough, '_set_immutable')
        self.immutable = patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_registration_is_named_as_the_runtime_looks_it_up(self):
        # The name the Kata runtime looked up in production for this
        # source (kata-types join_path: URL-safe base64, padding kept).
        self.config(block_passthrough_source_dir='/var/lib/zun/volumes',
                    group='volume')
        source = '/var/lib/zun/volumes/poc-' + VOL
        self.assertEqual(
            os.path.join(self.kata, 'L3Zhci9saWIvenVuL3ZvbHVtZXMvcG9jLWVmM'
                         'TQ3NDZjLTU4NDMtNGM2Ny05YmExLWQ2Y2JhZmMwZmIzOQ=='),
            passthrough.registration_dir(source))

    def _is_registered(self):
        return os.path.isdir(passthrough.registration_dir(
            passthrough.source_path(VOL)))

    def _registration(self):
        with open(passthrough._mount_info_path(VOL)) as f:
            return json.load(f)

    def _register(self, read_only=False):
        with mock.patch.object(passthrough, 'block_device',
                               return_value='/dev/rbd1'), \
                mock.patch.object(passthrough, '_device_number',
                                  return_value='251:16'):
            return passthrough.register(VOL, 'cinder-id',
                                        '/dev/rbd/pool/volume-x', read_only,
                                        'ext4')

    def test_register_names_the_device_as_a_direct_volume(self):
        source = self._register()

        self.assertEqual(os.path.join(self.sources, VOL), source)
        self.assertTrue(os.path.isdir(source))
        self.assertEqual({
            'volume-type': 'directvol',
            'device': '/dev/rbd1',
            'fstype': 'ext4',
            'options': ['rw'],
            'metadata': {
                'zun.volume_uuid': VOL,
                'zun.cinder_volume_id': 'cinder-id',
                'zun.device_link': '/dev/rbd/pool/volume-x',
                'zun.device_number': '251:16',
            }}, self._registration())
        self.assertTrue(self._is_registered())

    def test_qos_goes_into_the_metadata(self):
        with mock.patch.object(passthrough, 'block_device',
                               return_value='/dev/rbd1'), \
                mock.patch.object(passthrough, '_device_number',
                                  return_value='251:16'):
            passthrough.register(
                VOL, 'cinder-id', '/dev/rbd/pool/volume-x', False, 'ext4',
                qos={'io.katacontainers.volume.qos.total_bytes_sec': '10'})
        self.assertEqual(
            '10', self._registration()['metadata'][
                'io.katacontainers.volume.qos.total_bytes_sec'])

    def test_a_read_only_mount_is_registered_read_only(self):
        self._register(read_only=True)
        self.assertEqual(['ro'], self._registration()['options'])

    def test_unregister_removes_the_registration_and_the_source(self):
        source = self._register()

        passthrough.unregister(VOL)

        self.assertFalse(self._is_registered())
        self.assertFalse(os.path.exists(source))
        passthrough.unregister(VOL)     # and again, with nothing there

    def test_the_source_is_sealed_at_every_registration(self):
        source = self._register()
        self._register()

        self.assertEqual([mock.call(source, True)] * 2,
                         self.immutable.call_args_list)

    def test_a_source_that_cannot_be_sealed_is_still_registered(self):
        self.immutable.side_effect = OSError(25, 'not supported here')

        self._register()

        self.assertTrue(self._is_registered())

    def test_unregister_removes_a_source_something_was_copied_into(self):
        # What `docker cp` to a path on the volume left on the node, which
        # kept the volume connected and in use for good.
        source = self._register()
        os.mkdir(os.path.join(source, 'dir'))
        for name in ('up.txt', 'dir/more.txt'):
            with open(os.path.join(source, name), 'w') as f:
                f.write('hi\n')
        self.immutable.reset_mock()

        passthrough.unregister(VOL)

        self.assertFalse(os.path.exists(source))
        self.immutable.assert_called_once_with(source, False)

    def test_unregister_leaves_what_a_link_in_the_source_points_at(self):
        source = self._register()
        outside = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__('shutil').rmtree(
            outside, ignore_errors=True))
        kept = os.path.join(outside, 'kept')
        open(kept, 'w').close()
        os.symlink(outside, os.path.join(source, 'link'))

        passthrough.unregister(VOL)

        self.assertFalse(os.path.exists(source))
        self.assertTrue(os.path.exists(kept))

    def test_a_path_that_is_not_a_block_device_is_refused(self):
        with tempfile.NamedTemporaryFile() as f:
            self.assertRaises(exception.VolumeNotPrepared,
                              passthrough.block_device, f.name)
        self.assertRaises(exception.VolumeNotPrepared,
                          passthrough.block_device, '/nonexistent/dev')

    @mock.patch('zun.common.utils.execute')
    def test_a_filesystem_is_a_signature(self, mock_execute):
        mock_execute.return_value = ('/dev/rbd1: TYPE="ext4"\n', '')

        self.assertTrue(passthrough.has_signature('/dev/rbd1'))
        mock_execute.assert_called_once_with(
            'blkid', '-p', '/dev/rbd1', run_as_root=True,
            check_exit_code=[0, 2])

    @mock.patch('zun.common.utils.execute')
    def test_what_only_wipefs_sees_is_a_signature(self, mock_execute):
        mock_execute.side_effect = [('', ''), ('DEVICE OFFSET TYPE\n', '')]
        self.assertTrue(passthrough.has_signature('/dev/rbd1'))

    @mock.patch('zun.common.utils.execute')
    def test_a_blank_device_is_formatted(self, mock_execute):
        mock_execute.side_effect = [('', ''), ('', ''), ('', '')]

        self.assertTrue(passthrough.format_if_blank('/dev/rbd1', 'ext4'))
        mock_execute.assert_called_with('mkfs', '-t', 'ext4', '-F',
                                        '/dev/rbd1', run_as_root=True)

    @mock.patch('zun.common.utils.execute')
    def test_a_device_with_anything_on_it_is_not_formatted(self,
                                                           mock_execute):
        mock_execute.return_value = ('/dev/rbd1: TYPE="xfs"\n', '')

        self.assertFalse(passthrough.format_if_blank('/dev/rbd1', 'ext4'))
        self.assertNotIn('mkfs', [c[0][0] for c in
                                  mock_execute.call_args_list])

    @mock.patch('time.sleep')
    def test_waits_for_the_vm_to_close_the_device(self, mock_sleep):
        with mock.patch.object(passthrough, '_holders',
                               side_effect=[[42], [42], []]) as holders:
            passthrough.wait_released('/dev/rbd1', 30)
        self.assertEqual(3, holders.call_count)

    @mock.patch('time.sleep')
    def test_a_device_still_open_is_not_called_released(self, mock_sleep):
        with mock.patch.object(passthrough, '_holders', return_value=[42]):
            self.assertRaises(exception.ZunException,
                              passthrough.wait_released, '/dev/rbd1', 0)

    def test_holders_finds_a_process_with_the_device_open(self):
        with tempfile.NamedTemporaryFile() as f:
            self.assertIn(os.getpid(), passthrough._holders(f.name))
        self.assertEqual([], passthrough._holders('/nonexistent/dev'))

    def test_the_registration_is_one_json_document(self):
        self._register()
        path = os.path.join(
            passthrough.registration_dir(passthrough.source_path(VOL)),
            passthrough.MOUNT_INFO)
        with open(path) as f:
            json.load(f)
        self.assertFalse(os.path.exists(path + '.tmp'))


class TestQosMetadata(base.TestCase):

    def _info(self, specs):
        return {'driver_volume_type': 'rbd', 'data': {'qos_specs': specs}}

    def test_front_end_qos_becomes_the_runtime_s_keys(self):
        self.assertEqual(
            {'io.katacontainers.volume.qos.total_bytes_sec': '104857600',
             'io.katacontainers.volume.qos.total_iops_sec': '500',
             'io.katacontainers.volume.qos.size_iops_sec': '4096'},
            passthrough.qos_metadata(self._info({
                'total_bytes_sec': '104857600', 'total_iops_sec': 500,
                'size_iops_sec': '4096'})))

    def test_the_json_a_mapping_keeps_is_read_too(self):
        self.assertEqual(
            {'io.katacontainers.volume.qos.write_bytes_sec': '1000'},
            passthrough.qos_metadata(json.dumps(
                self._info({'write_bytes_sec': '1000'}))))

    def test_keys_the_runtime_does_not_know_are_passed_over(self):
        # It would refuse the volume for them.
        self.assertEqual(
            {'io.katacontainers.volume.qos.read_iops_sec_max': '20'},
            passthrough.qos_metadata(self._info({
                'read_iops_sec_max': '20',
                'read_iops_sec_max_length': '60',
                'total_iops_sec_per_gb': '10'})))

    def test_no_specs_is_no_limit(self):
        for info in (None, '', {}, {'data': {}}, self._info(None),
                     self._info({}), self._info('total_bytes_sec=1')):
            self.assertEqual({}, passthrough.qos_metadata(info))

    def test_a_value_that_is_no_rate_is_refused(self):
        # Run without it, the volume would not be limited at all.
        for value in ('0', '-5', '1.5', 'fast', 0, True, 10 ** 15 + 1):
            self.assertRaises(
                exception.VolumeNotPrepared, passthrough.qos_metadata,
                self._info({'total_bytes_sec': value}))
