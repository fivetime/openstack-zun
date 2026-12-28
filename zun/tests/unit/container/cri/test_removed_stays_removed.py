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

"""What the runtime still has of a container is not news about it."""

from unittest import mock

import grpc

from zun.common import consts
from zun.common import exception
from zun.container.cri import driver as cri_driver
from zun.tests import base


class RemovedStaysRemovedTest(base.TestCase):

    def setUp(self):
        super(RemovedStaysRemovedTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)

        def exited(context, container):
            container.status = consts.STOPPED
            return container
        self.driver._show_container = mock.Mock(side_effect=exited)

    def _show(self, **fields):
        container = mock.Mock(container_id='c-1', task_state=None, **fields)
        return self.driver.show(None, container).status

    def test_one_removed_when_it_ended_is_not_stopped_again(self):
        self.assertEqual(consts.DELETED, self._show(
            auto_remove=True, status=consts.DELETED))

    def test_one_that_has_just_ended_is_asked_about(self):
        self.assertEqual(consts.STOPPED, self._show(
            auto_remove=True, status=consts.RUNNING))


class _Refused(grpc.RpcError):

    def __init__(self, details):
        self._details = details

    def code(self):
        return grpc.StatusCode.UNKNOWN

    def details(self):
        return self._details


class ProgramThatIsNotThereTest(base.TestCase):

    #: As the two agents say it (dragonball's, production 2026-12-28).
    SAID = ('failed to exec in container: failed to start exec "3e01": '
            'Others("... rpc status: Status { code: INTERNAL, message: '
            '\\"the file tar was not found\\\\n\\\\nStack backtrace:',
            'failed to exec in container: exec: "tar": executable file not '
            'found in $PATH: unknown')

    def setUp(self):
        super(ProgramThatIsNotThereTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.container = mock.Mock(container_id='c-1', uuid='u-1',
                                   status=consts.RUNNING)

    def _without_tar(self, said):
        def run(container_id, argv, timeout):
            if argv[0] == 'tar':
                raise _Refused(said)
            if 'stat -c' in argv[-1]:
                return 0, b"5|81a4|0|'/f'", b''
            return 0, b'', b''
        self.driver._exec_in_container = mock.Mock(side_effect=run)

    def test_a_copy_out_says_which(self):
        for said in self.SAID:
            self._without_tar(said)
            exc = self.assertRaises(exception.Invalid,
                                    self.driver.get_archive,
                                    None, self.container, '/f')
            self.assertIn('exec: "tar": executable file not found', str(exc))

    def test_a_copy_in_says_which(self):
        for said in self.SAID:
            self._without_tar(said)
            exc = self.assertRaises(exception.Invalid,
                                    self.driver.put_archive,
                                    None, self.container, '/', b'x')
            self.assertIn('exec: "tar": executable file not found', str(exc))

    def test_a_command_ends_as_dockers_does(self):
        for said in self.SAID:
            self._without_tar(said)
            output, code = self.driver.execute_run('c-1', ['tar', '-c'])
            self.assertEqual(127, code)

    def test_another_failure_is_still_one(self):
        self._without_tar('the agent is not answering')
        self.assertRaises(grpc.RpcError, self.driver.execute_run,
                          'c-1', ['tar', '-c'])
