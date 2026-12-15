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

import os
import shutil
import tempfile
from unittest import mock

from zun.container.cri import driver as cri_driver
from zun.tests import base

PROBES = {'k8s_probes': {'readiness': {'httpGet': {'port': 80}}}}


class ProbeHelperMountTest(base.TestCase):
    """The helper reaches a container with probes, or the node says so.

    zun-compute runs in a pod, and a hostPath the chart mounts is created
    empty on a node the helper was never put on. An empty directory mounted
    into the container looks like a working mount and every httpGet or
    tcpSocket probe fails without a word on the node.
    """

    def setUp(self):
        super(ProbeHelperMountTest, self).setUp()
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        cri_driver.CONF.set_override('probe_helper_path', self.dir)
        self.drv = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.container = mock.Mock(healthcheck=PROBES)
        patcher = mock.patch.object(cri_driver, 'LOG')
        self.log = patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_helper_is_mounted_read_only(self):
        open(os.path.join(self.dir, 'probe'), 'w').close()
        mount = self.drv._probe_helper_mount(self.container)
        self.assertEqual(self.dir, mount.host_path)
        self.assertTrue(mount.readonly)
        self.log.warning.assert_not_called()

    def test_an_empty_directory_is_said_and_not_mounted(self):
        self.assertIsNone(self.drv._probe_helper_mount(self.container))
        self.log.warning.assert_called_once()

    def test_no_directory_is_said_and_not_mounted(self):
        cri_driver.CONF.set_override('probe_helper_path',
                                     os.path.join(self.dir, 'absent'))
        self.assertIsNone(self.drv._probe_helper_mount(self.container))
        self.log.warning.assert_called_once()

    def test_a_container_without_probes_gets_nothing(self):
        open(os.path.join(self.dir, 'probe'), 'w').close()
        self.assertIsNone(self.drv._probe_helper_mount(
            mock.Mock(healthcheck=None)))
