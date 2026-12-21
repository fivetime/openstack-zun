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

import gzip
import hashlib
import os
import shutil
import tarfile
import tempfile

from zun.container.cri import commit as cri_commit
from zun.tests import base


class TestLayerOfAnUpperDirectory(base.BaseTestCase):
    """An overlay's upper directory, written out as an image layer."""

    def setUp(self):
        super(TestLayerOfAnUpperDirectory, self).setUp()
        self.upper = tempfile.mkdtemp()
        self.out = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.upper, True)
        self.addCleanup(shutil.rmtree, self.out, True)

    def _layer(self):
        target = os.path.join(self.out, 'layer.tar.gz')
        made = cri_commit.layer_from_directory(self.upper, target)
        with open(target, 'rb') as fd:
            blob = fd.read()
        self.assertEqual('sha256:' + hashlib.sha256(blob).hexdigest(),
                         made['digest'])
        self.assertEqual(len(blob), made['size'])
        plain = gzip.decompress(blob)
        self.assertEqual('sha256:' + hashlib.sha256(plain).hexdigest(),
                         made['diff_id'])
        with tarfile.open(target) as archive:
            return {m.name: m for m in archive.getmembers()}, archive

    def test_files_directories_and_links_keep_what_they_are(self):
        os.makedirs(os.path.join(self.upper, 'etc/app'))
        with open(os.path.join(self.upper, 'etc/app/conf'), 'w') as fd:
            fd.write('x=1\n')
        os.chmod(os.path.join(self.upper, 'etc/app/conf'), 0o640)
        os.symlink('conf', os.path.join(self.upper, 'etc/app/link'))

        members, _a = self._layer()

        self.assertEqual({'etc', 'etc/app', 'etc/app/conf', 'etc/app/link'},
                         set(members))
        self.assertTrue(members['etc/app'].isdir())
        self.assertEqual(0o640, members['etc/app/conf'].mode & 0o777)
        self.assertEqual(4, members['etc/app/conf'].size)
        self.assertEqual('conf', members['etc/app/link'].linkname)

    def test_the_same_directory_makes_the_same_layer(self):
        os.makedirs(os.path.join(self.upper, 'b'))
        os.makedirs(os.path.join(self.upper, 'a'))
        first = cri_commit.layer_from_directory(
            self.upper, os.path.join(self.out, '1'))
        second = cri_commit.layer_from_directory(
            self.upper, os.path.join(self.out, '2'))
        self.assertEqual(first['diff_id'], second['diff_id'])

    def test_a_file_removed_is_a_whiteout_of_the_image(self):
        os.makedirs(os.path.join(self.upper, 'etc'))
        try:
            os.mknod(os.path.join(self.upper, 'etc/gone'),
                     0o600 | 0o020000, os.makedev(0, 0))
        except PermissionError:
            self.skipTest('needs to make a device')

        members, _a = self._layer()

        self.assertIn('etc/.wh.gone', members)
        self.assertNotIn('etc/gone', members)
        self.assertTrue(members['etc/.wh.gone'].isreg())
        self.assertEqual(0, members['etc/.wh.gone'].size)

    def test_a_directory_made_anew_hides_what_the_image_had_there(self):
        os.makedirs(os.path.join(self.upper, 'var/cache'))
        try:
            os.setxattr(os.path.join(self.upper, 'var/cache'),
                        'trusted.overlay.opaque', b'y')
        except OSError:
            self.skipTest('needs trusted attributes')

        members, _a = self._layer()

        self.assertIn('var/cache/.wh..wh..opq', members)

    def test_a_directory_renamed_is_refused_not_lost(self):
        os.makedirs(os.path.join(self.upper, 'moved'))
        try:
            os.setxattr(os.path.join(self.upper, 'moved'),
                        'trusted.overlay.redirect', b'/was')
        except OSError:
            self.skipTest('needs trusted attributes')

        self.assertRaises(ValueError, cri_commit.layer_from_directory,
                          self.upper, os.path.join(self.out, 'l'))

    def test_what_the_runtime_made_to_mount_over_is_left_out(self):
        for name in ('proc', 'sys', 'dev', 'etc', 'srv/proc'):
            os.makedirs(os.path.join(self.upper, name))
        for name in ('etc/hosts', 'etc/hostname', 'etc/resolv.conf'):
            open(os.path.join(self.upper, name), 'w').close()
        with open(os.path.join(self.upper, 'etc/motd'), 'w') as fd:
            fd.write('hi')

        members, _a = self._layer()

        self.assertEqual({'etc', 'etc/motd', 'srv', 'srv/proc'},
                         set(members))

    def test_a_hosts_file_the_container_wrote_is_kept(self):
        os.makedirs(os.path.join(self.upper, 'etc'))
        with open(os.path.join(self.upper, 'etc/hosts'), 'w') as fd:
            fd.write('10.0.0.1 db\n')

        members, _a = self._layer()

        self.assertIn('etc/hosts', members)
