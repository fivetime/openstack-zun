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

"""Storage of a capsule's members, decided by the capsule."""

from unittest import mock

from zun.common import exception
from zun.compute import manager
import zun.conf
from zun import objects
from zun.tests import base

CONF = zun.conf.CONF


class TestCapsuleDisk(base.TestCase):

    def setUp(self):
        super(TestCapsuleDisk, self).setUp()
        self.config(default_disk=10)
        self.manager = manager.Manager.__new__(manager.Manager)
        self.driver = mock.Mock()
        self.manager._get_driver = mock.Mock(return_value=self.driver)
        self.manager._fail_container = mock.Mock()
        self.capsule = objects.Capsule(disk=None)
        self.members = [mock.Mock(disk=0), mock.Mock(disk=3),
                        mock.Mock(disk=None)]
        self.capsule.init_containers = []
        self.capsule.containers = []

    def _check(self):
        with mock.patch.object(objects.Capsule, 'init_containers',
                               self.members[:1], create=True), \
                mock.patch.object(objects.Capsule, 'containers',
                                  self.members[1:], create=True):
            self.manager._check_support_disk_quota(None, self.capsule)

    def test_each_member_has_its_own(self):
        self.driver.node_support_disk_quota.return_value = True
        self._check()
        self.assertEqual([10, 3, 10], [m.disk for m in self.members])
        self.assertEqual(23, self.capsule.disk)
        self.members[0].save.assert_called_once_with(None)
        self.members[1].save.assert_not_called()

    def test_what_was_placed_for_scratch_volumes_is_kept(self):
        self.driver.node_support_disk_quota.return_value = True
        self.capsule.disk = 138
        self._check()
        self.assertEqual(138, self.capsule.disk)

    def test_a_node_that_cannot_refuses_what_was_asked_for(self):
        self.driver.node_support_disk_quota.return_value = False
        self.assertRaises(exception.Invalid, self._check)
        self.members[1].disk = None
        self._check()
        self.assertEqual(0, self.members[0].disk)


class TestCapsuleVolumes(base.TestCase):

    def test_the_capsule_says_how_a_volume_is_handed_over(self):
        # A member's record need not name a runtime. Asked about the member,
        # the driver would go by the node's default.
        m = manager.Manager.__new__(manager.Manager)
        m.host = 'here'
        driver = mock.Mock()
        m._get_driver = mock.Mock(return_value=driver)
        capsule = objects.Capsule()
        member = mock.Mock(uuid='member')
        volmap = mock.Mock(connection_info=None, contents=None)
        with mock.patch.object(objects.Capsule, 'init_containers', [],
                               create=True), \
                mock.patch.object(objects.Capsule, 'containers', [member],
                                  create=True):
            m._attach_volumes(mock.Mock(), capsule, {'member': [volmap]})
        self.assertIs(capsule,
                      driver.attach_volume.call_args[1]['container'])
        self.assertEqual('member', volmap.container_uuid)
