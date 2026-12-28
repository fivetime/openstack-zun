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

"""`docker cp` out of a container, of more than one message carries.

The whole archive went into one RPC reply. Over the broker's limit the
caller waited out the RPC timeout for a reply that was never sent; on a
Docker host the archive was read whole first, into the memory of a
process that has the node's. And what is only asked before a copy, what
is at a path, read all of it too.
"""

import contextlib
import io
import stat
from unittest import mock

import grpc
from oslo_db import exception as db_exc
from oslo_utils import units

from zun.common import exception
import zun.conf
from zun.container.cri import driver as cri_driver
from zun.container.docker import driver as docker_driver
from zun.db.sqlalchemy import api as db_api
from zun.tests import base

CONF = zun.conf.CONF


class DockerArchiveTest(base.TestCase):

    def setUp(self):
        super(DockerArchiveTest, self).setUp()
        self.docker = mock.Mock(timeout=60)
        client = contextlib.contextmanager(lambda: (yield self.docker))
        self.useFixture_ = mock.patch.object(
            docker_driver.docker_utils, 'docker_client', client)
        self.useFixture_.start()
        self.addCleanup(self.useFixture_.stop)
        self.drv = docker_driver.DockerDriver.__new__(
            docker_driver.DockerDriver)
        self.container = mock.Mock(container_id='cid', uuid='u',
                                   runtime='runc')
        self.read = 0
        self.closed = False

    def _endless(self):
        try:
            while True:
                self.read += units.Mi
                yield b'x' * units.Mi
        finally:
            self.closed = True

    def test_no_more_is_read_than_may_be_answered(self):
        self.docker.get_archive.return_value = (self._endless(), {})
        exc = self.assertRaises(exception.ArchiveTooLarge,
                                self.drv.get_archive, None, self.container,
                                '/big')
        self.assertEqual(413, exc.code)
        self.assertEqual((CONF.compute.archive_max_mb + 1) * units.Mi,
                         self.read)
        self.assertTrue(self.closed)

    def test_one_that_fits_is_whole(self):
        self.docker.get_archive.return_value = (
            (piece for piece in (b'ab', b'cd')), {'name': 'f'})
        self.assertEqual((b'abcd', {'name': 'f'}), self.drv.get_archive(
            None, self.container, '/f'))
        self.docker.get_archive.return_value = (io.BytesIO(b'abcd'), {})
        self.assertEqual(b'abcd', self.drv.get_archive(
            None, self.container, '/f')[0])

    def test_what_is_there_is_told_without_reading_it(self):
        self.docker.get_archive.return_value = (self._endless(), {'size': 9})
        self.assertEqual((b'', {'size': 9}), self.drv.get_archive(
            None, self.container, '/big', stat_only=True))
        self.assertEqual(0, self.read)


class _Refused(grpc.RpcError):
    def __init__(self, code):
        self._code = code

    def code(self):
        return self._code

    def details(self):
        return ''


class CriArchiveTest(base.TestCase):

    def setUp(self):
        super(CriArchiveTest, self).setUp()
        self.drv = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.container = mock.Mock(container_id='cid', uuid='u')
        patcher = mock.patch.object(self.drv, '_stat_in_container',
                                    return_value={'name': 'f'})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _get(self, **kwargs):
        with mock.patch.object(self.drv, '_exec_in_container',
                               **kwargs) as self.ran:
            return self.drv.get_archive(None, self.container, '/f')

    def test_more_than_the_runtime_sends_back_is_too_large(self):
        self.assertRaises(
            exception.ArchiveTooLarge, self._get,
            side_effect=_Refused(grpc.StatusCode.RESOURCE_EXHAUSTED))

    def test_and_so_is_more_than_the_broker_carries(self):
        self.assertRaises(
            exception.ArchiveTooLarge, self._get,
            return_value=(0, b'x' * (11 * units.Mi + 1), b''))

    def test_another_failure_is_itself(self):
        self.assertRaises(
            grpc.RpcError, self._get,
            side_effect=_Refused(grpc.StatusCode.UNAVAILABLE))

    def test_what_is_there_is_told_without_reading_it(self):
        with mock.patch.object(self.drv, '_exec_in_container') as ran:
            self.assertEqual((b'', {'name': 'f'}), self.drv.get_archive(
                None, self.container, '/f', stat_only=True))
        ran.assert_not_called()


class CriStatTest(base.TestCase):

    def _stat(self, mode):
        drv = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        with mock.patch.object(drv, '_exec_in_container', return_value=(
                0, b"12|%x|1700000000|'/x'\n" % mode, b'')):
            return drv._stat_in_container(mock.Mock(), '/x')

    def test_it_is_written_as_docker_writes_it(self):
        self.assertEqual(0o644, self._stat(stat.S_IFREG | 0o644)['mode'])
        self.assertEqual(1 << 31 | 0o755,
                         self._stat(stat.S_IFDIR | 0o755)['mode'])
        self.assertEqual(1 << 27 | 0o777,
                         self._stat(stat.S_IFLNK | 0o777)['mode'])
        self.assertEqual('2023-11-14T22:13:20Z',
                         self._stat(stat.S_IFREG)['mtime'])


class ValueTooLongTest(base.TestCase):
    """An environment over 64 KiB was an internal error."""

    def _create(self, said):
        session = mock.MagicMock()
        session.__enter__.return_value.flush.side_effect = \
            db_exc.DBDataError(Exception(said))
        connection = db_api.Connection.__new__(db_api.Connection)
        with mock.patch.object(db_api, '_session_for_write',
                               return_value=session):
            session.__exit__.return_value = False
            connection.create_container(None, {'uuid': 'u'})

    def test_it_is_said_which(self):
        exc = self.assertRaises(
            exception.Invalid, self._create,
            '(1406, "Data too long for column \'environment\' at row 1")')
        self.assertIn('environment', str(exc))
        self.assertEqual(400, exc.code)

    def test_the_limit_said_is_the_columns_own(self):
        for column, limit in (('workdir', '255 characters'),
                              ('environment', '64 KiB')):
            exc = self.assertRaises(
                exception.Invalid, self._create,
                '(1406, "Data too long for column \'%s\' at row 1")' % column)
            self.assertIn(limit, str(exc))

    def test_other_bad_data_is_still_an_error(self):
        self.assertRaises(db_exc.DBDataError, self._create, '(1264, "x")')
