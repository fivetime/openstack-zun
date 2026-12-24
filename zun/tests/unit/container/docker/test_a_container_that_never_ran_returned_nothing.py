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

"""A container that has not run has returned nothing, and 0 is not nothing.

docker says ExitCode 0 of a container it has only created, and that was
written to the record as what the container returned. One made to be
removed when it ends is gone from the runtime the moment it does: the
record is marked deleted, and what it returned is written a moment
later from the event that told of the ending. Whoever waits for it
takes an absent code to mean "not written yet" and asks again; the 0
left from before the start read as written, and `docker run --rm` of a
command that failed came back 0 (production, once in 156, 2026-12-24).
"""

from unittest import mock

from zun.container.docker import driver as docker_driver
from zun.tests import base

CREATED = {'Status': 'created', 'Running': False, 'ExitCode': 0,
           'StartedAt': '0001-01-01T00:00:00Z',
           'FinishedAt': '0001-01-01T00:00:00Z'}
EXITED = {'Status': 'exited', 'Running': False, 'ExitCode': 0,
          'StartedAt': '2026-12-24T19:50:05Z',
          'FinishedAt': '2026-12-24T19:50:06Z'}


def _driver():
    return docker_driver.DockerDriver.__new__(docker_driver.DockerDriver)


class TestWhatTheStateSays(base.TestCase):

    def _populate(self, state, before=None):
        container = mock.Mock(task_state=None, exit_code=before)
        _driver()._populate_container_state(container, state, force=True)
        return container

    def test_one_only_created_has_no_exit_code(self):
        self.assertIsNone(self._populate(CREATED).exit_code)

    def test_one_that_ran_and_returned_0_has_it(self):
        self.assertEqual(0, self._populate(EXITED).exit_code)

    def test_one_that_failed_has_what_it_returned(self):
        failed = dict(EXITED, ExitCode=63)
        self.assertEqual(63, self._populate(failed).exit_code)


class TestWhatIsAskedOfTheRuntime(base.TestCase):

    def _record(self, state, before=None):
        container = mock.Mock(exit_code=before, container_id='c')
        docker = mock.Mock()
        docker.inspect_container.return_value = {'State': state}
        driver = _driver()
        with mock.patch.object(driver, '_populate_what_the_runtime_did'):
            driver._record_exit_code(container, docker)
        return container

    def test_one_only_created_has_no_exit_code(self):
        self.assertIsNone(self._record(CREATED).exit_code)

    def test_one_that_failed_has_what_it_returned(self):
        failed = dict(EXITED, ExitCode=63)
        self.assertEqual(63, self._record(failed).exit_code)
