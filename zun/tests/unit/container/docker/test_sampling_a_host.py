#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
#    implied. See the License for the specific language governing
#    permissions and limitations under the License.

"""One container the runtime is slow about does not cost a host its readings.

dockerd answers for a container that is being restarted in seconds
where it answers for a steady one in milliseconds (measured: 0.2-4.4 s
against 0.005-0.016 s). Asked one after the other, a handful of
crash-looping containers took the whole host past the time the API
waits for it, and every container on it went without a reading
(CeilometerZunHostReadStalled, 2026-12-31).
"""

import contextlib
import threading
import time
from unittest import mock

from zun.container.docker import driver as docker_driver
import zun.conf
from zun.tests import base
from zun.tests.unit.container.docker import test_raw_stats

CONF = zun.conf.CONF


class TestSamplingAHost(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = docker_driver.DockerDriver.__new__(
            docker_driver.DockerDriver)
        self.slow = set()
        self.at_once = 0
        self.most_at_once = 0
        self.lock = threading.Lock()

        def stats(container_id, **kwargs):
            with self.lock:
                self.at_once += 1
                self.most_at_once = max(self.most_at_once, self.at_once)
            try:
                time.sleep(2.0 if container_id in self.slow else 0.05)
                return dict(test_raw_stats.LIVE_READING)
            finally:
                with self.lock:
                    self.at_once -= 1

        @contextlib.contextmanager
        def client(*args, **kwargs):
            docker = mock.Mock()
            docker.stats.side_effect = stats
            yield docker

        p = mock.patch.object(docker_driver.docker_utils, 'docker_client',
                              client)
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def _containers(n):
        return [mock.Mock(container_id='c%d' % i, uuid='u%d' % i)
                for i in range(n)]

    def test_they_are_asked_about_together(self):
        began = time.monotonic()

        found = self.driver.sample_counters(self.context,
                                            self._containers(12))

        self.assertEqual(12, len(found))
        self.assertGreater(self.most_at_once, 1)
        self.assertLess(time.monotonic() - began, 0.5)

    def test_the_slow_ones_are_left_out_and_the_rest_answered(self):
        CONF.set_override('sample_deadline', 1, group='docker')
        self.slow = {'c0', 'c1', 'c2'}
        began = time.monotonic()

        found = self.driver.sample_counters(self.context,
                                            self._containers(8))

        self.assertEqual({'u3', 'u4', 'u5', 'u6', 'u7'}, set(found))
        self.assertLess(time.monotonic() - began, 1.8)

    def test_one_that_fails_costs_only_its_own_reading(self):
        def stats(container_id, **kwargs):
            if container_id == 'c1':
                raise RuntimeError('no such container')
            return dict(test_raw_stats.LIVE_READING)

        @contextlib.contextmanager
        def client(*args, **kwargs):
            docker = mock.Mock()
            docker.stats.side_effect = stats
            yield docker

        with mock.patch.object(docker_driver.docker_utils, 'docker_client',
                               client):
            found = self.driver.sample_counters(self.context,
                                                self._containers(3))

        self.assertEqual({'u0', 'u2'}, set(found))

    def test_none_with_a_runtime_id_asks_nothing(self):
        self.assertEqual({}, self.driver.sample_counters(
            self.context, [mock.Mock(container_id=None, uuid='u')]))
