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

"""A VM that will not stop from within is ended from without.

Measured on the testbed: a process holding a lock on an NFS export whose
server was gone could not be killed, so the sandbox neither stopped nor was
removed, and the capsule could not be deleted until the server came back.
"""

import os
import shutil
import signal
import tempfile
from unittest import mock

import grpc

from zun.container.cri import driver as cri_driver
from zun.tests import base


class _Deadline(grpc.RpcError):

    def code(self):
        return grpc.StatusCode.DEADLINE_EXCEEDED


class KillVmTest(base.TestCase):

    def setUp(self):
        super(KillVmTest, self).setUp()
        self.proc = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.proc)
        self._process('10', '/opt/kata/bin/qemu-system-x86_64', 'sandbox-aa')
        self._process('11', '/opt/kata/bin/qemu-system-x86_64', 'sandbox-aab')
        # Speaks of the sandbox, and is not its VM.
        self._process('12', '/usr/bin/bash', 'sandbox-aa')
        os.mkdir(os.path.join(self.proc, '13'))
        os.mkdir(os.path.join(self.proc, 'sys'))
        patcher = mock.patch('os.kill')
        self.kill = patcher.start()
        self.addCleanup(patcher.stop)

    def _process(self, pid, exe, name):
        path = os.path.join(self.proc, pid)
        os.mkdir(path)
        os.symlink(exe, os.path.join(path, 'exe'))
        with open(os.path.join(path, 'cmdline'), 'w') as f:
            f.write('\0'.join([exe, '-name', name, '-kernel', 'k', '']))

    def test_only_the_vm_of_the_sandbox(self):
        self.assertTrue(
            cri_driver.CriDriver._kill_vm('aa', proc=self.proc))
        self.kill.assert_called_once_with(10, signal.SIGKILL)
        self.assertFalse(
            cri_driver.CriDriver._kill_vm('cc', proc=self.proc))

    def _delete(self, stop_error, remove_errors=None, vm=True):
        driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        driver.runtime_stub = mock.Mock()
        driver.runtime_stub.StopPodSandbox.side_effect = stop_error
        driver.runtime_stub.RemovePodSandbox.side_effect = remove_errors
        order = mock.Mock()
        order.attach_mock(driver.runtime_stub.RemovePodSandbox, 'remove')
        with mock.patch.object(driver, '_kill_vm',
                               return_value=vm) as kill, \
                mock.patch('time.sleep'), \
                mock.patch.object(driver, '_systemd_cgroups',
                                  return_value=False), \
                mock.patch.object(driver, '_sandbox_cgroup_parent',
                                  return_value='/none'), \
                mock.patch.object(driver, '_runtime_of'):
            order.attach_mock(kill, 'kill')
            driver._delete_sandbox(None, mock.Mock(), 'aa')
        return [call[0] for call in order.mock_calls]

    def test_killed_before_the_removal_waits_for_it_too(self):
        self.assertEqual(['kill', 'remove'], self._delete(_Deadline()))

    def test_the_runtime_is_given_time_to_notice(self):
        self.assertEqual(
            ['kill', 'remove', 'remove'],
            self._delete(_Deadline(), [_Deadline(), mock.Mock()]))

    def test_not_tried_for_ever(self):
        self.assertRaises(_Deadline, self._delete, _Deadline(),
                          [_Deadline()] * 5)
        self.assertRaises(_Deadline, self._delete, _Deadline(),
                          [_Deadline(), mock.Mock()], vm=False)

    def test_one_that_stops_is_left_to_the_runtime(self):
        self.assertEqual(['remove'], self._delete(None))
