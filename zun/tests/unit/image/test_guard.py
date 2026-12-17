# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import datetime
import http.server
import json
import os
import threading
import time
from unittest import mock

import docker
import grpc
from oslo_utils import timeutils

from zun.common import exception
from zun.compute import reasons
import zun.conf
from zun.container.cri import driver as cri_driver
from zun.container.docker import utils as docker_utils
from zun.db import api as dbapi
from zun.image import guard
from zun.tests.unit.db import base as db_base

CONF = zun.conf.CONF
GiB = 1024 ** 3
REF = 'harbor.example.com/cache-p/ghcr.io/org/app@sha256:' + '1' * 64


class Disk(object):
    """A file system of 100 GiB with a tenth of it to stay free."""

    def __init__(self, free):
        self.free = free

    def __call__(self, path):
        return os.statvfs_result(
            (4096, 4096, 100 * GiB // 4096, self.free // 4096,
             self.free // 4096, 0, 0, 0, 0, 255))


class GuardTestCase(db_base.DbTestCase):

    def setUp(self):
        super().setUp()
        self.disk = Disk(50 * GiB)
        for patch in (mock.patch('os.statvfs', self.disk),
                      mock.patch.object(guard, '_LOOK_EVERY', 0.01),
                      mock.patch.object(guard, '_fresh', {}),
                      mock.patch('random.uniform', return_value=0.02)):
            patch.start()
            self.addCleanup(patch.stop)
        self.config(image_disk_reserve_percent=10,
                    image_pull_wait_timeout=5, group='compute')
        self.driver = mock.Mock()
        self.driver.image_disk_path.return_value = '/images'
        self.driver.local_image_id.return_value = None

    def _pulling(self, size=None):
        return guard.pulling(self.driver, 'p', REF, size)

    def _under_way(self):
        return dbapi.count_image_pulls(self.context, 'p')


class LimitsTest(GuardTestCase):

    def test_an_image_over_the_quota(self):
        self.config(image_size=2, group='quota')
        with self._pulling(lambda: 2 * GiB):
            pass
        pull = mock.Mock()

        def too_large():
            with self._pulling(lambda: 2 * GiB + 600 * 1024 ** 2):
                pull()
        e = self.assertRaises(exception.ImageTooLarge, too_large)
        pull.assert_not_called()
        # The tenant is told, in these words.
        self.assertIn('2.6 GiB', reasons.for_tenant(e, 'fallback'))
        # What the project has of its own comes before the default.
        dbapi.quota_create(self.context, 'p', 'image_size', -1)
        too_large()
        pull.assert_called_once_with()

    def test_one_pull_waits_for_another(self):
        self.config(image_pulls=1, group='quota')
        with mock.patch.object(
                guard.dbapi, 'begin_image_pull',
                side_effect=[None, None, 7]) as begin, \
                mock.patch.object(guard.dbapi, 'end_image_pull') as end:
            with self._pulling():
                end.assert_not_called()
        self.assertEqual(3, begin.call_count)
        end.assert_called_once_with(mock.ANY, 7)

    def test_waiting_ends(self):
        self.config(image_pull_wait_timeout=0, group='compute')
        self.config(image_pulls=1, group='quota')
        with self._pulling():
            self.assertEqual(1, self._under_way())
            e = self.assertRaises(exception.ImagePullsExceeded,
                                  self._pulling().__enter__)
            self.assertIn('quota', reasons.for_tenant(e, 'fallback'))
        self.assertEqual(0, self._under_way())
        with self._pulling():
            pass

    def test_none_at_all_does_not_wait(self):
        self.config(image_pulls=0, group='quota')
        with mock.patch.object(guard.dbapi, 'begin_image_pull',
                               return_value=None) as begin:
            self.assertRaises(exception.ImagePullsExceeded,
                              self._pulling().__enter__)
        begin.assert_called_once()

    def test_a_failed_pull_is_counted_no_longer(self):
        def fails():
            with self._pulling():
                raise ValueError('the registry')
        self.assertRaises(ValueError, fails)
        self.assertEqual(0, self._under_way())


class CountedPullsTest(db_base.DbTestCase):

    def _begin(self, project='p', limit=2, seconds=60):
        return dbapi.begin_image_pull(
            self.context, project, 'host1', limit,
            timeutils.utcnow() + datetime.timedelta(seconds=seconds))

    def test_per_project_whatever_the_host(self):
        first = self._begin()
        self.assertIsNotNone(self._begin())
        self.assertIsNone(self._begin())
        self.assertIsNotNone(self._begin(project='q'))
        self.assertIsNotNone(self._begin(limit=-1))
        self.assertEqual(3, dbapi.count_image_pulls(self.context, 'p'))
        dbapi.end_image_pull(self.context, first)
        self.assertEqual(2, dbapi.count_image_pulls(self.context, 'p'))

    def test_of_a_node_that_went_away(self):
        lost = self._begin(limit=1, seconds=-1)
        self.assertEqual(0, dbapi.count_image_pulls(self.context, 'p'))
        renewed = self._begin(limit=1)
        self.assertIsNotNone(renewed)
        # Its row is gone, so that it cannot come back by a renewal.
        dbapi.renew_image_pull(
            self.context, lost,
            timeutils.utcnow() + datetime.timedelta(seconds=60))
        self.assertEqual(1, dbapi.count_image_pulls(self.context, 'p'))

    def test_renewed(self):
        pull = self._begin(limit=1, seconds=1)
        later = timeutils.utcnow() + datetime.timedelta(seconds=90)
        dbapi.renew_image_pull(self.context, pull, later)
        with mock.patch('oslo_utils.timeutils.utcnow',
                        return_value=later - datetime.timedelta(seconds=1)):
            self.assertIsNone(self._begin(limit=1))


class FreeSpaceTest(GuardTestCase):

    def test_a_pull_is_stopped(self):
        stopped = threading.Event()

        def pull():
            with self._pulling():
                with guard.stopped_by(stopped.set):
                    self.disk.free = 10 * GiB
                    self.assertFalse(stopped.wait(0.1))
                    self.disk.free = 10 * GiB - 4096
                    self.assertTrue(stopped.wait(5))
                    raise exception.ZunException('whatever it fails with')
        e = self.assertRaises(exception.NoRoomForImage, pull)
        self.assertIn('room', reasons.for_tenant(e, 'fallback'))

    def test_stopped_before_there_is_something_to_stop(self):
        stopped = mock.Mock()

        def pull():
            with self._pulling():
                self.disk.free = 0
                while not guard._current.watch.stopped:
                    time.sleep(0.01)
                with guard.stopped_by(stopped):
                    raise exception.ZunException('x')
        self.assertRaises(exception.NoRoomForImage, pull)
        stopped.assert_called_once_with()

    def test_stopped_as_if_it_had_ended(self):
        def pull():
            with self._pulling():
                self.disk.free = 0
                while not guard._current.watch.stopped:
                    time.sleep(0.01)
        self.assertRaises(exception.NoRoomForImage, pull)
        # Stopped too late: it is there.
        self.disk.free = 50 * GiB
        self.driver.local_image_id.return_value = 'sha256:abc'
        pull()

    def test_outside_of_a_pull_nothing_is_stopped(self):
        with guard.stopped_by(None):
            pass

    def test_a_short_node_pulls_only_what_it_has(self):
        self.disk.free = 9 * GiB
        self.assertRaises(exception.NoRoomForImage,
                          self._pulling().__enter__)
        self.assertEqual(0, self._under_way())
        self.driver.local_image_id.return_value = 'sha256:abc'
        with self._pulling():
            pass

        def a_new_one_of_the_same_name():
            stopped = threading.Event()
            with self._pulling(), guard.stopped_by(stopped.set):
                self.disk.free = 8 * GiB
                self.assertTrue(stopped.wait(5))
                raise exception.ZunException('x')
        self.assertRaises(exception.NoRoomForImage,
                          a_new_one_of_the_same_name)

    def test_a_disk_that_cannot_be_read_stops_nothing(self):
        with mock.patch('os.statvfs', side_effect=OSError('gone')):
            with self._pulling():
                pass
        self.driver.image_disk_path.return_value = None
        with self._pulling():
            pass

    def test_an_image_is_fresh_after_its_pull(self):
        self.driver.local_image_id.return_value = 'sha256:abc'
        with self._pulling():
            pass
        self.assertTrue(guard.is_fresh('sha256:abc'))
        self.assertFalse(guard.is_fresh('sha256:def'))
        with mock.patch('time.monotonic',
                        return_value=time.monotonic() + 601):
            self.assertFalse(guard.is_fresh('sha256:abc'))


class StoppedRuntimesTest(GuardTestCase):
    """Against servers that never end a pull by themselves."""

    def _stopped(self, pull, began, hung_up):
        def guarded():
            with self._pulling():
                threading.Thread(target=self._fill, args=(began,)).start()
                pull()
        started = time.monotonic()
        self.assertRaises(exception.NoRoomForImage, guarded)
        self.assertLess(time.monotonic() - started, 20)
        # What makes the runtime give up, too.
        self.assertTrue(hung_up.wait(10))

    def _fill(self, began):
        began.wait(10)
        self.disk.free = 0

    def test_the_cri(self):
        began, cancelled = threading.Event(), threading.Event()

        class Pull(object):
            cancel = staticmethod(cancelled.set)

            @staticmethod
            def result():
                began.set()
                cancelled.wait(30)
                # ⚠️ Not a grpc.RpcError.
                raise grpc.FutureCancelledError()
        stub = mock.Mock()
        stub.PullImage.future.return_value = Pull
        self._stopped(
            lambda: cri_driver._Bounded(stub).PullImage('request'),
            began, cancelled)
        stub.PullImage.future.assert_called_once_with(
            'request', timeout=CONF.cri_pull_timeout)

    def _docker(self, answer):
        asked = []

        class Daemon(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_POST(self):
                asked.append((self.path, self.headers))
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Transfer-Encoding', 'chunked')
                self.end_headers()
                answer(self)

            def say(self, line):
                line = json.dumps(line).encode() + b'\r\n'
                self.wfile.write(b'%x\r\n%s\r\n' % (len(line), line))
                self.wfile.flush()

            def log_message(self, *args):
                pass
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Daemon)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = docker.APIClient(
            'tcp://127.0.0.1:%d' % server.server_port, version='1.43')
        self.addCleanup(client.close)
        return client, asked

    def test_docker(self):
        began, hung_up = threading.Event(), threading.Event()

        def answer(handler):
            handler.say({'status': 'Extracting'})
            began.set()
            # Returns when the other side is gone, and says nothing more:
            # an unpacking layer has no progress to report.
            handler.connection.recv(1)
            hung_up.set()
        client, asked = self._docker(answer)
        self._stopped(
            lambda: docker_utils.pull(client, 'h/p/app', 'sha256:1', {
                'username': 'u', 'password': 'p'}), began, hung_up)
        path, headers = asked[0]
        self.assertIn('fromImage=h%2Fp%2Fapp', path)
        self.assertIn('X-Registry-Auth', headers)

    def test_docker_says_it_failed_after_it_began(self):
        def answer(handler):
            handler.say({'status': 'Pulling'})
            handler.say({'error': 'no space left'})
            handler.wfile.write(b'0\r\n\r\n')
        client, _asked = self._docker(answer)
        self.assertRaisesRegex(docker.errors.APIError, 'no space left',
                               docker_utils.pull, client, 'app', 'v1')
