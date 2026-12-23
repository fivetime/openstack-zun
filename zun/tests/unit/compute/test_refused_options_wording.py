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


class TestRefusedOptionsWording(base.TestCase):
    """One option is "it" and several are "them"."""

    def _reason(self, unenforceable):
        mgr = manager.Manager.__new__(manager.Manager)
        driver = mock.Mock()
        driver.get_host_default_base_size.return_value = None
        driver.node_support_disk_quota.return_value = True
        driver.unenforceable_limits.return_value = unenforceable
        container = mock.Mock(disk=1, shm_size=None, memory=None)
        with mock.patch.object(mgr, '_get_driver', return_value=driver), \
                mock.patch.object(mgr, '_fail_container') as fail:
            self.assertRaises(exception.Invalid,
                              mgr._check_support_disk_quota,
                              mock.Mock(), container)
        return fail.call_args[0][2]

    def test_one_option(self):
        self.assertEqual(
            'This host cannot apply --shm-size, so the container was not '
            'created rather than started without it.',
            self._reason([('shm_size', '--shm-size')]))

    def test_several_options(self):
        self.assertEqual(
            'This host cannot apply --pids-limit, --shm-size, so the '
            'container was not created rather than started without them.',
            self._reason([('pids_limit', '--pids-limit'),
                          ('shm_size', '--shm-size')]))
