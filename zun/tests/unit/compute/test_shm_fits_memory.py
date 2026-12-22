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

from zun.common import exception
from zun.compute import manager
from zun.tests import base


class TestShmFitsMemory(base.TestCase):
    """A /dev/shm larger than the memory limit is refused with its reason."""

    def _check(self, **fields):
        mgr = manager.Manager.__new__(manager.Manager)
        driver = mock.Mock()
        driver.get_host_default_base_size.return_value = None
        driver.unenforceable_limits.return_value = []
        driver.node_support_disk_quota.return_value = True
        container = mock.Mock(disk=1, **fields)
        with mock.patch.object(mgr, '_get_driver', return_value=driver), \
                mock.patch.object(mgr, '_fail_container') as fail:
            try:
                mgr._check_support_disk_quota(mock.Mock(), container)
            finally:
                self.failed = fail
        return container

    def test_a_size_above_the_limit_is_refused_and_says_why(self):
        self.assertRaises(exception.Invalid, self._check,
                          shm_size=512, memory='256')

        reason = self.failed.call_args[0][2]
        self.assertIn('512', reason)
        self.assertIn('256', reason)
        self.assertTrue(self.failed.call_args[1]['unset_host'])

    def test_a_size_within_the_limit_passes(self):
        self._check(shm_size=256, memory='256')
        self.failed.assert_not_called()

    def test_no_memory_limit_is_no_bound(self):
        self._check(shm_size=4096, memory=None)
        self.failed.assert_not_called()

    def test_no_size_asked_for_is_nothing_to_check(self):
        self._check(shm_size=None, memory='256')
        self.failed.assert_not_called()
