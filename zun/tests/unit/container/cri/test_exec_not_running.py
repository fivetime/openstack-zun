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

"""An exec in a container that has exited is the caller's conflict.

The record can still say Running for a moment after the VM or the process
died. containerd then refuses the exec with status UNKNOWN and the words
"container is in CONTAINER_EXITED state"; left as it is, that reaches the
log as an unexpected error with its whole stack, and the caller as a 500.
"""

from unittest import mock

import grpc

from zun.common import exception
from zun.container.cri import driver as cri_driver
from zun.tests import base


class _RpcError(grpc.RpcError):

    def __init__(self, code, details):
        self._code = code
        self._details = details

    def code(self):
        return self._code

    def details(self):
        return self._details


_EXITED = _RpcError(grpc.StatusCode.UNKNOWN,
                    'container is in CONTAINER_EXITED state')
_OTHER = _RpcError(grpc.StatusCode.UNAVAILABLE, 'connection refused')


class ExecNotRunningTest(base.TestCase):

    def setUp(self):
        super(ExecNotRunningTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.container = mock.Mock(container_id='abc', uuid='u-1')

    def test_a_streamed_exec_in_an_exited_container_is_a_conflict(self):
        self.driver.runtime_stub.Exec.side_effect = _EXITED
        self.assertRaises(
            exception.Conflict, self.driver.execute_create_stream,
            None, self.container, ['ls'], True)

    def test_an_interactive_exec_in_an_exited_container_is_a_conflict(self):
        self.driver.runtime_stub.Exec.side_effect = _EXITED
        self.assertRaises(
            exception.Conflict, self.driver.execute_create,
            None, self.container, ['sh'], interactive=True)

    def test_a_plain_exec_in_an_exited_container_is_a_conflict(self):
        self.driver.runtime_stub.ExecSync.side_effect = _EXITED
        self.assertRaises(exception.Conflict, self.driver.execute_run,
                          'abc', ['ls'])

    def test_other_runtime_errors_are_left_as_they_are(self):
        self.driver.runtime_stub.Exec.side_effect = _OTHER
        self.driver.runtime_stub.ExecSync.side_effect = _OTHER
        self.assertRaises(_RpcError, self.driver.execute_create_stream,
                          None, self.container, ['ls'], True)
        self.assertRaises(_RpcError, self.driver.execute_run, 'abc', ['ls'])
