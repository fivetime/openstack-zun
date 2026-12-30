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

from oslo_serialization import jsonutils

from zun.common import exception
from zun.tests import base
from zun.volume import driver

EXPORT = '10.0.0.1:/volumes/a'


class TestTheShareIsTheWorkloadsOwn(base.TestCase):
    """Whose share a VM may mount is asked of the workload, not the caller.

    A capsule is moved off a dead host, or rebuilt, by an operator: the
    request's project is then not the capsule's.
    """

    def setUp(self):
        super(TestTheShareIsTheWorkloadsOwn, self).setUp()
        self.nfs = driver.NFS()
        self.context.project_id = 'operator'
        for name, value in (('export_paths', [EXPORT]),
                            ('share_project', 'tenant')):
            patcher = mock.patch.object(driver.manila, name,
                                        return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _volmap(self, project):
        volume = mock.Mock(volume_provider='nfs', contents=jsonutils.dumps(
            {'export': EXPORT, 'shareID': 'share-1'}))
        return mock.Mock(volume=volume, volume_provider='nfs',
                         project_id=project)

    def test_a_share_of_the_workloads_project_is_mounted(self):
        self.nfs.attach(self.context, self._volmap('tenant'), in_guest=True)

    def test_a_share_of_another_project_is_refused(self):
        self.assertRaises(exception.VolumeNotPrepared, self.nfs.attach,
                          self.context, self._volmap('somebody-else'),
                          in_guest=True)

    def test_the_callers_own_share_is_not_the_workloads(self):
        driver.manila.share_project.return_value = 'operator'
        self.assertRaises(exception.VolumeNotPrepared, self.nfs.attach,
                          self.context, self._volmap('tenant'),
                          in_guest=True)

    def test_a_mapping_without_a_project_falls_back_to_the_caller(self):
        driver.manila.share_project.return_value = 'operator'
        self.nfs.attach(self.context, self._volmap(None), in_guest=True)
