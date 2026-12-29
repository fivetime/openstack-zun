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

"""A container whose program the runtime refused never ran.

docker leaves it created, with 126 or 127 for its exit code. The docker
driver took no code from a created container, so it read as 0; containerd
gives every refused start a 128.
"""

from unittest import mock

from zun.container.cri import driver as cri_driver
from zun.container.docker import driver as docker_driver
from zun import objects
from zun.tests import base


class TestOnDocker(base.TestCase):

    def _returned(self, **state):
        return docker_driver.DockerDriver._has_returned(state)

    def test_a_refused_start_has_a_code(self):
        self.assertTrue(self._returned(Status='created', ExitCode=126,
                                       Running=False))

    def test_one_only_created_has_none(self):
        self.assertFalse(self._returned(Status='created', ExitCode=0,
                                        Running=False))


class TestOnCRI(base.TestCase):

    DENIED = ('failed to start containerd task: rpc error: exec: '
              '\\"/etc/passwd\\": permission denied')
    MISSING = 'the file /nope was not found: no such file or directory'

    def _recorded(self, kind, message, reason='StartError', code=128):
        driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        driver.runtime_stub = mock.Mock()
        status = driver.runtime_stub.ContainerStatus.return_value.status
        status.exit_code = code
        status.reason = reason
        status.message = message
        status.started_at = 0
        container = mock.Mock(spec=kind, status_detail=None,
                              container_id='c1')
        driver._record_exit(container)
        return container.exit_code, container.status_detail

    def test_one_that_may_not_be_run_is_126(self):
        self.assertEqual((126, 'exit:126'),
                         self._recorded(objects.Container, self.DENIED))

    def test_one_that_is_missing_is_127(self):
        self.assertEqual((127, 'exit:127'),
                         self._recorded(objects.Container, self.MISSING))

    def test_any_other_refusal_stays_as_it_is(self):
        self.assertEqual((128, 'exit:128'),
                         self._recorded(objects.Container, 'no such user'))

    def test_a_capsules_stays_as_kubernetes_has_it(self):
        self.assertEqual((128, 'exit:128'),
                         self._recorded(objects.CapsuleContainer, self.DENIED))

    def test_a_program_that_ran_keeps_its_own(self):
        self.assertEqual((3, 'exit:3'),
                         self._recorded(objects.Container, self.MISSING,
                                        reason='Error', code=3))
