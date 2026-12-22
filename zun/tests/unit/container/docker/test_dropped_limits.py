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

import zun.conf
from zun.container.docker import driver as docker_driver
from zun.tests import base

CONF = zun.conf.CONF


class TestDroppedLimits(base.TestCase):
    """A limit a runtime is known to drop is said, not passed on."""

    def _asked(self, **fields):
        defaults = dict(pids_limit=None, shm_size=None, runtime=None)
        defaults.update(fields)
        drv = docker_driver.DockerDriver.__new__(docker_driver.DockerDriver)
        return drv.unenforceable_limits(mock.Mock(**defaults))

    def test_every_runtime_is_trusted_unless_listed(self):
        self.assertEqual([], self._asked(pids_limit=64, shm_size=128,
                                         runtime='kata-qemu'))

    def test_a_pids_limit_under_a_runtime_that_drops_it(self):
        CONF.set_override('runtimes_dropping_pids_limit', ['kata-qemu'])

        self.assertEqual([('pids_limit', '--pids-limit')],
                         self._asked(pids_limit=64, shm_size=128,
                                     runtime='kata-qemu'))
        self.assertEqual([], self._asked(pids_limit=64, runtime='runc'))

    def test_a_shm_size_under_a_runtime_that_drops_it(self):
        CONF.set_override('runtimes_dropping_shm_size', ['kata-qemu'])
        CONF.set_override('container_runtime', 'kata-qemu')

        self.assertEqual([('shm_size', '--shm-size')],
                         self._asked(pids_limit=64, shm_size=128))

    def test_nothing_asked_for_is_nothing_refused(self):
        CONF.set_override('runtimes_dropping_pids_limit', ['kata-qemu'])
        CONF.set_override('runtimes_dropping_shm_size', ['kata-qemu'])

        self.assertEqual([], self._asked(runtime='kata-qemu'))
