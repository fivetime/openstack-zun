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

"""Scratch directories of a capsule kept inside its Kata VM."""

import json
import os
import shutil
import subprocess
import tempfile
from unittest import mock

from oslo_utils import units

from zun.common import exception
import zun.conf
from zun.container.cri import driver as cri_driver
from zun.tests import base
from zun.volume import driver as volume_driver
from zun.volume import guest_volume
from zun.volume import passthrough

CONF = zun.conf.CONF
VOL = 'ef14746c-5843-4c67-9ba1-d6cbafc0fb39'
MAPPING_A = '0f1b2f0e-58a5-4a7c-9a0c-0a6f5a7c1d01'
MAPPING_B = '0f1b2f0e-58a5-4a7c-9a0c-0a6f5a7c1d02'


class _Base(base.TestCase):

    def setUp(self):
        super(_Base, self).setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.config(kata_direct_volumes_dir=os.path.join(self.root, 'kata'),
                    block_passthrough_source_dir=os.path.join(
                        self.root, 'sources'),
                    volume_dir=os.path.join(self.root, 'mnt'),
                    guest_volume_runtimes=['kata-qemu'],
                    group='volume')
        patcher = mock.patch.object(passthrough, '_set_immutable')
        patcher.start()
        self.addCleanup(patcher.stop)
        # The real mkfs is run in a test of its own below.
        patcher = mock.patch('zun.common.utils.execute')
        self.execute = patcher.start()
        self.addCleanup(patcher.stop)
        self.driver = volume_driver.EmptyDir()

    def _volmap(self, mapping=MAPPING_A, sub_path=None, read_only=False,
                provider='emptydir', **options):
        volmap = mock.Mock(volume_provider=provider, sub_path=sub_path,
                           read_only=read_only, container_path='/data')
        volmap.uuid = mapping
        volmap.volume.uuid = VOL
        volmap.volume.contents = json.dumps(options)
        return volmap

    def _registration(self, source):
        with open(os.path.join(passthrough.registration_dir(source),
                               passthrough.MOUNT_INFO)) as f:
            return json.load(f)

    @property
    def image(self):
        return os.path.join(self.root, 'mnt', VOL, 'disk.img')


class TestEmptyDirInGuest(_Base):

    def test_disk_is_an_image_of_a_fixed_size(self):
        source = self.driver.guest_mount(None, self._volmap())
        self.assertEqual(
            {'volume-type': 'directvol', 'device': self.image,
             'fstype': 'ext4', 'options': ['rw'],
             'metadata': {'sharedInPod': 'true', 'subPath': 'data'}},
            self._registration(source))
        size = os.path.getsize(self.image)
        self.assertGreaterEqual(size, 10 * units.Gi)
        self.assertLess(size, 12 * units.Gi)
        self.assertLess(os.stat(self.image).st_blocks * 512, units.Mi)

    def test_size_limit_is_the_size_up_to_the_largest(self):
        self.config(empty_dir_max_size=2, group='volume')
        for limit, low, high in ((64 * units.Mi, 64 * units.Mi, 90 * units.Mi),
                                 (500 * units.Gi, 2 * units.Gi, 3 * units.Gi)):
            self.driver.guest_mount(None, self._volmap(sizeLimit=limit))
            size = os.path.getsize(self.image)
            self.assertTrue(low < size < high, size)
            self.driver.detach(None, self._volmap())

    def test_containers_of_the_capsule_get_the_same_image(self):
        a = self.driver.guest_mount(None, self._volmap(MAPPING_A))
        with open(self.image, 'r+b') as f:
            f.write(b'written')
        b = self.driver.guest_mount(
            None, self._volmap(MAPPING_B, sub_path='logs/app'))
        self.assertNotEqual(a, b)
        self.assertEqual(self.image, self._registration(a)['device'])
        self.assertEqual(self.image, self._registration(b)['device'])
        self.assertEqual('data/logs/app',
                         self._registration(b)['metadata']['subPath'])
        # Not made again over what a container has written.
        with open(self.image, 'rb') as f:
            self.assertEqual(b'written', f.read(7))

    def test_memory_is_a_tmpfs_of_the_guest(self):
        source = self.driver.guest_mount(None, self._volmap(
            medium='Memory', sizeLimit=65536))
        self.assertEqual(
            {'volume-type': 'tmpfs', 'device': VOL, 'fstype': 'tmpfs',
             'options': ['mode=777', 'size=65536'],
             'metadata': {'sharedInPod': 'true'}},
            self._registration(source))
        self.execute.assert_not_called()

    def test_a_directory_of_before_stays_on_the_node(self):
        # Made by a compute service that did not know the runtime yet, with
        # files in it that other containers of the capsule still use.
        os.makedirs(os.path.join(self.root, 'mnt', VOL))
        self.assertIsNone(self.driver.guest_mount(None, self._volmap()))
        self.assertIsNone(self.driver.guest_mount(
            None, self._volmap(medium='Memory')))
        self.assertFalse(os.path.exists(self.image))

    def test_detach_leaves_nothing(self):
        sources = [self.driver.guest_mount(None, self._volmap(mapping))
                   for mapping in (MAPPING_A, MAPPING_B)]
        self.driver.detach(None, self._volmap())
        for path in sources:
            self.assertFalse(os.path.exists(path))
            self.assertFalse(os.path.exists(
                passthrough.registration_dir(path)))
        self.assertEqual([], os.listdir(os.path.join(self.root, 'mnt')))
        self.assertEqual([], os.listdir(os.path.join(self.root, 'sources')))

    def test_an_image_that_could_not_be_made_leaves_nothing(self):
        self.execute.side_effect = exception.ZunException('no space')
        self.assertRaises(exception.ZunException, self.driver.guest_mount,
                          None, self._volmap())
        self.assertEqual([], os.listdir(os.path.join(self.root, 'mnt')))


class TestImage(_Base):

    def test_the_filesystem_holds_what_was_asked_for(self):
        if not shutil.which('mkfs.ext4') or not shutil.which('dumpe2fs'):
            self.skipTest('no e2fsprogs here')

        self.execute.side_effect = (
            lambda *cmd, **kwargs: subprocess.run(cmd, check=True))
        for limit in (units.Mi, 64 * units.Mi, units.Gi, 10 * units.Gi,
                      100 * units.Gi):
            directory = os.path.join(self.root, 'mnt', str(limit))
            image = guest_volume.make_image(
                directory, guest_volume.image_size(limit), 0o777)
            out = subprocess.run(['dumpe2fs', '-h', image], check=True,
                                 capture_output=True, text=True).stdout
            facts = dict(line.split(':', 1) for line in out.splitlines()
                         if ':' in line)
            free = int(facts['Free blocks']) * int(facts['Block size'])
            self.assertGreaterEqual(free, limit)
            self.assertLess(os.stat(image).st_blocks * 512, 64 * units.Mi)
            out = subprocess.run(['debugfs', '-R', 'stat data', image],
                                 check=True, capture_output=True,
                                 text=True).stdout
            self.assertIn('Mode:  0777', out)
            self.assertEqual(['disk.img'], os.listdir(directory))


class TestCriMounts(_Base):

    def setUp(self):
        super(TestCriMounts, self).setUp()
        self.cri = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.cri.volume_drivers = {
            'emptydir': self.driver, 'local': volume_driver.Local(),
            'nfs': volume_driver.NFS()}

    def test_a_listed_runtime_gets_what_stands_for_the_volume(self):
        mounts = self.cri._get_mounts(
            None, [self._volmap(read_only=True)], 'kata-qemu')
        self.assertEqual(guest_volume.source_path(VOL, MAPPING_A),
                         mounts[0].host_path)
        self.assertEqual('/data', mounts[0].container_path)
        self.assertTrue(mounts[0].readonly)

    def test_another_runtime_gets_the_directory(self):
        mounts = self.cri._get_mounts(None, [self._volmap()], 'runsc')
        path = os.path.join(self.root, 'mnt', VOL)
        self.assertEqual(path, mounts[0].host_path)
        self.assertEqual(0o777, os.stat(path).st_mode & 0o777)

    def test_sub_path_is_never_resolved_on_the_node(self):
        # What a path leads to inside a volume is the tenant's to choose.
        for runtime, provider in (('runsc', 'emptydir'),
                                  ('kata-qemu', 'nfs'),
                                  ('kata-qemu', 'local')):
            self.assertRaises(
                exception.VolumeNotPrepared, self.cri._get_mounts, None,
                [self._volmap(sub_path='a', provider=provider)], runtime)

    def test_memory_on_the_node_is_mounted_once(self):
        volmaps = [self._volmap(mapping, medium='Memory', sizeLimit=4096)
                   for mapping in (MAPPING_A, MAPPING_B)]
        with mock.patch('os.path.ismount', side_effect=[False, True]):
            self.cri._get_mounts(None, volmaps, 'runsc')
        self.execute.assert_called_once_with(
            'mount', '-t', 'tmpfs', '-o', 'mode=777,size=4096', 'tmpfs',
            os.path.join(self.root, 'mnt', VOL), run_as_root=True)
