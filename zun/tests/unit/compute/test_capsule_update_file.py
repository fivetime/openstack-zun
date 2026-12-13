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

"""Rewriting a file a capsule has mounted, while it runs."""

import os
import shutil
import tempfile
from unittest import mock

from oslo_serialization import base64
from oslo_utils import uuidutils

from zun.common import exception
from zun.compute import manager
from zun import objects
from zun.tests.unit.db import base
from zun.volume import driver as volume_driver

PATH = '/var/run/secrets/token'


class TestCapsuleUpdateFile(base.DbTestCase):

    def setUp(self):
        super(TestCapsuleUpdateFile, self).setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.config(volume_dir=self.root, group='volume')
        self.manager = manager.Manager.__new__(manager.Manager)
        self.driver = mock.Mock()
        self.driver.update_file_volume.side_effect = (
            lambda context, volmap, contents:
            volume_driver.Local().update_file(context, volmap, contents))
        self.manager._get_driver = mock.Mock(return_value=self.driver)
        self.manager.driver = self.driver
        self.capsule = mock.Mock(uuid=uuidutils.generate_uuid())
        self.capsule.init_containers = [
            mock.Mock(uuid=uuidutils.generate_uuid())]
        self.capsule.containers = [
            mock.Mock(uuid=uuidutils.generate_uuid()) for _ in range(2)]

    def _file(self, *members, provider='local'):
        volume = objects.Volume(
            self.context, volume_provider=provider, contents=self._b64('old'),
            user_id='u', project_id=self.context.project_id)
        volume.create(self.context)
        for member in members:
            objects.VolumeMapping(
                self.context, container_uuid=member.uuid, volume_id=volume.id,
                volume_provider=provider, container_path=PATH, user_id='u',
                project_id=self.context.project_id).create(self.context)
        directory = os.path.join(self.root, volume.uuid)
        os.makedirs(directory)
        path = os.path.join(directory, volume.uuid)
        with open(path, 'w') as f:
            f.write('old')
        return volume, path

    @staticmethod
    def _b64(text):
        return base64.encode_as_text(text)

    def _update(self, path=PATH):
        self.manager.capsule_update_file(self.context, self.capsule, path,
                                         self._b64('new'))

    def test_the_file_is_found_under_the_members(self):
        volume, path = self._file(*self.capsule.containers)
        inode = os.stat(path).st_ino
        self._update()
        with open(path) as f:
            self.assertEqual('new', f.read())
        self.assertEqual(inode, os.stat(path).st_ino)
        # One file behind both members, written once, and remembered: a
        # member made again gets the file from the record.
        self.assertEqual(1, self.driver.update_file_volume.call_count)
        self.assertEqual(
            self._b64('new'),
            objects.Volume.get_by_id(self.context, volume.id).contents)

    def test_a_file_only_an_init_container_has(self):
        _volume, path = self._file(self.capsule.init_containers[0])
        self._update()
        with open(path) as f:
            self.assertEqual('new', f.read())

    def test_different_files_at_one_path_are_left_alone(self):
        paths = [self._file(member)[1] for member in self.capsule.containers]
        self.assertRaises(exception.Invalid, self._update)
        for path in paths:
            with open(path) as f:
                self.assertEqual('old', f.read())

    def test_not_a_file(self):
        self._file(self.capsule.containers[0], provider='emptydir')
        self.assertRaises(exception.Invalid, self._update)

    def test_nothing_there_names_the_path(self):
        error = self.assertRaises(exception.VolumeMappingNotFound,
                                  self._update, '/nowhere')
        self.assertIn('/nowhere', str(error))
