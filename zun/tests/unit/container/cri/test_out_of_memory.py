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

"""That a container ended for want of memory is on its record.

The exit code is 137 for that and for a plain kill alike, so the code
alone does not tell whoever owns the container which it was.
"""

from unittest import mock

from zun.container.cri import driver as cri_driver
from zun.criapi import api_pb2
from zun.objects.container import Container
from zun.tests import base
from zun.tests.unit.db import utils


class OutOfMemoryTest(base.TestCase):

    def _ended(self, **status):
        driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        driver.runtime_stub = mock.Mock()
        driver.runtime_stub.ContainerStatus.return_value = (
            api_pb2.ContainerStatusResponse(
                status=api_pb2.ContainerStatus(**status)))
        container = Container(self.context, **utils.get_test_container())
        container.status_detail = None
        container.oom_killed = None
        driver._record_exit(container)
        return container

    def test_a_container_out_of_memory_says_so(self):
        ended = self._ended(exit_code=137, reason='OOMKilled')
        self.assertIs(True, ended.oom_killed)
        self.assertEqual(137, ended.exit_code)

    def test_one_that_was_killed_does_not(self):
        self.assertIs(
            False, self._ended(exit_code=137, reason='Error').oom_killed)

    def test_a_runtime_that_gives_no_reason_is_not_quoted(self):
        self.assertIsNone(self._ended(exit_code=137).oom_killed)
