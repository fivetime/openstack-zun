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

import http.server
import json
import os
import threading
import time
from unittest import mock

import docker
import grpc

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
                      mock.patch.object(guard, '_limits', {}),
                      mock.patch.object(guard, '_queues', {})):
            patch.start()
            self.addCleanup(patch.stop)
        self.config(image_disk_reserve_percent=10,
                    image_pull_wait_timeout=5, group='compute')
        self.driver = mock.Mock()
        self.driver.image_disk_path.return_value = '/images'
        self.driver.local_image_id.return_value = None

    def _pulling(self, size=None):
        return guard.pulling(self.driver, 'p', REF, size)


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
        guard._limits.clear()
        dbapi.quota_create(self.context, 'p', 'image_size', -1)
        too_large()
        pull.assert_called_once_with()

    def _pull(self, project, name):
        def pull():
            with guard.pulling(self.driver, project, REF):
                self.under_way.append(name)
                self.assertTrue(self.ends[name].wait(10))
                self.under_way.remove(name)
            self.ended.append(name)
        self.ends[name] = threading.Event()
        thread = threading.Thread(target=pull)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.ends[name].set)

    def _until(self, *names):
        for _ in range(500):
            if self.under_way == list(names):
                break
            time.sleep(0.01)
        # And stays so.
        time.sleep(0.05)
        self.assertEqual(list(names), self.under_way)

    def test_one_too_many_waits_in_the_order_they_came(self):
        self.under_way, self.ended, self.ends = [], [], {}
        # Threads share the one connection of sqlite in memory badly.
        with mock.patch.object(guard, '_limit', return_value=2):
            for name in 'abcd':
                self._pull('p', name)
                time.sleep(0.02)
            self._until('a', 'b')
            # Of another project, so it does not wait.
            self._pull('q', 'other')
            self._until('a', 'b', 'other')
            self.ends['b'].set()
            self._until('a', 'other', 'c')
            for name in ('a', 'c', 'other'):
                self.ends[name].set()
            self._until('d')
            self.ends['d'].set()
            self._until()
        self.assertEqual({}, guard._queues)

    def test_a_raised_quota_helps_who_is_waiting(self):
        self.under_way, self.ended, self.ends = [], [], {}
        with mock.patch.object(guard, '_LIMITS_FOR', 0.05), \
                mock.patch.object(guard, '_limit', return_value=1) as limit:
            self._pull('p', 'a')
            self._until('a')
            self._pull('p', 'b')
            self._until('a')
            limit.return_value = 2
            self._until('a', 'b')
            for end in self.ends.values():
                end.set()
            self._until()

    def test_waiting_ends(self):
        self.config(image_pull_wait_timeout=0, group='compute')
        self.config(image_pulls=1, group='quota')
        with self._pulling():
            e = self.assertRaises(exception.ImagePullsExceeded,
                                  self._pulling().__enter__)
            self.assertIn('quota', reasons.for_tenant(e, 'fallback'))
        with self._pulling():
            pass
        self.assertEqual({}, guard._queues)

    def test_none_at_all_does_not_wait(self):
        self.config(image_pulls=0, group='quota')
        started = time.monotonic()
        self.assertRaises(exception.ImagePullsExceeded,
                          self._pulling().__enter__)
        self.assertLess(time.monotonic() - started, 2)

    def test_a_failed_pull_is_counted_no_longer(self):
        def fails():
            with self._pulling():
                raise ValueError('the registry')
        self.assertRaises(ValueError, fails)
        self.assertEqual({}, guard._queues)

    def test_limits_are_not_read_for_every_pull(self):
        with mock.patch.object(guard.quota.QUOTAS, 'get_project_quotas',
                               wraps=guard.quota.QUOTAS.get_project_quotas
                               ) as read:
            for _ in range(3):
                with self._pulling(lambda: 1):
                    pass
            read.assert_called_once()
            later = time.monotonic() + 31
            with mock.patch('time.monotonic', return_value=later):
                guard._limit('p', 'image_size')
            self.assertEqual(2, read.call_count)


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
        self.assertEqual({}, guard._queues)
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
