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

"""`docker cp` and a volume passed to its VM as a block device.

dockerd copies on the node, where such a volume is an empty directory. A
file put there was reported written and was not on the volume, a file on
the volume was reported missing, and the directory, no longer empty, kept
the volume connected after its container was gone.
"""

import contextlib
import io
import tarfile
from unittest import mock

from zun.common import exception
import zun.conf
from zun.container.docker import driver
from zun.tests import base

CONF = zun.conf.CONF


def _tar(*names):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode='w') as archive:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 2
            archive.addfile(info, io.BytesIO(b'hi'))
    return out.getvalue()


class TestArchiveOnPassedVolume(base.TestCase):

    def setUp(self):
        super(TestArchiveOnPassedVolume, self).setUp()
        self.config(block_passthrough_runtimes=['kata'], group='volume')
        self.docker = mock.Mock(timeout=60)
        self.docker.get_archive.return_value = (io.BytesIO(b'tar'), {})
        client = contextlib.contextmanager(lambda: (yield self.docker))
        patcher = mock.patch.object(driver.docker_utils, 'docker_client',
                                    client)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.drv = driver.DockerDriver.__new__(driver.DockerDriver)
        self.container = mock.Mock(container_id='cid', uuid='u',
                                   runtime='kata')
        self.volmaps = [mock.Mock(container_path='/data'),
                        mock.Mock(container_path='/node-mounted')]
        patcher = mock.patch.object(
            driver.objects.VolumeMapping, 'list_by_container',
            return_value=self.volmaps)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            driver.DockerDriver, 'uses_block_passthrough',
            side_effect=lambda container, volmap:
                volmap.container_path == '/data')
        patcher.start()
        self.addCleanup(patcher.stop)

    def _put(self, path, data=b'tar'):
        return self.drv.put_archive(mock.Mock(), self.container, path, data)

    def _get(self, path):
        return self.drv.get_archive(mock.Mock(), self.container, path)

    def test_what_stands_for_a_volume_let_go_is_there_for_the_copy(self):
        # Production, 2027-01-01: a stopped container lets go of its
        # volume, and what stood for it on the node went with that.
        # dockerd mounts all of a container to copy into any of it, and
        # answered every copy with "Could not find the file /".
        waits = {'/data': True}
        volumes = mock.Mock()
        with mock.patch.object(
                driver.at_start, 'waiting',
                side_effect=lambda v: waits.get(v.container_path, False)), \
                mock.patch.object(driver.DockerDriver, '_get_volume_driver',
                                  return_value=volumes):
            self._put('/etc')
            volumes.passthrough_source.assert_called_once_with(
                mock.ANY, self.volmaps[0])
            self._get('/etc/hosts')
            self.assertEqual(2, volumes.passthrough_source.call_count)
            # One that is attached has the volume's own, left as it is.
            waits['/data'] = False
            self._put('/etc')
            self.assertEqual(2, volumes.passthrough_source.call_count)
        self.assertEqual(2, self.docker.put_archive.call_count)

    def test_a_put_onto_the_volume_is_refused(self):
        for path in ('/data', '/data/', '/data/sub', 'data',
                     '/tmp/../data/sub'):
            e = self.assertRaises(exception.Invalid, self._put, path)
            self.assertIn('/data is a volume', str(e))
        self.docker.put_archive.assert_not_called()

    def test_a_get_from_the_volume_is_refused(self):
        for path in ('/data', '/data/f.txt'):
            self.assertRaises(exception.Invalid, self._get, path)
        self.docker.get_archive.assert_not_called()

    def test_an_archive_put_above_with_a_member_on_the_volume(self):
        self.assertRaises(exception.Invalid, self._put, '/',
                          _tar('etc/a', 'data/up.txt'))
        self.assertRaises(exception.Invalid, self._put, '/',
                          _tar('/data/up.txt'))
        self.docker.put_archive.assert_not_called()

    def test_paths_off_the_volume_go_to_the_daemon(self):
        archive = _tar('database/up.txt')
        self._put('/', archive)
        self._put('/tmp')
        self._put('/data2')
        self._put('/node-mounted/x')
        self._get('/etc/hostname')

        self.assertEqual(
            [mock.call('cid', '/', archive), mock.call('cid', '/tmp', b'tar'),
             mock.call('cid', '/data2', b'tar'),
             mock.call('cid', '/node-mounted/x', b'tar')],
            self.docker.put_archive.call_args_list)
        self.docker.get_archive.assert_called_once_with('cid',
                                                        '/etc/hostname')

    def test_a_runtime_that_passes_nothing_through_is_not_asked(self):
        self.container.runtime = 'runc'

        self._put('/data')

        driver.objects.VolumeMapping.list_by_container.assert_not_called()
        self.docker.put_archive.assert_called_once()
