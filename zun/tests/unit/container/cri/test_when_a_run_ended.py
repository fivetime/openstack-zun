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

"""When a run ended, as the runtime has it.

The docker driver records it and this one did not: a stopped container
was shown the moment somebody last looked at it, and one its policy had
brought back showed no end at all where docker keeps the end of the run
before (portainer-test, zun-worker4, 2027-01-01).
"""

import datetime
from unittest import mock

from zun.common import consts
from zun.container.cri import driver as cri_driver
from zun.tests import base

ENDED = 1798789236123456789     # 2027-01-01 07:40:36.123456789


class TestWhenARunEnded(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.container = mock.Mock(
            uuid='u-1', container_id='c-1', status=consts.STOPPED,
            container_type=consts.TYPE_CONTAINER, status_detail=None,
            exit_code=None, finished_at=None)

    def _status(self, **said):
        said.setdefault('reason', '')
        said.setdefault('message', '')
        said.setdefault('started_at', 0)
        self.driver.runtime_stub.ContainerStatus.return_value = mock.Mock(
            status=mock.Mock(**said))

    def test_one_that_ended_by_itself(self):
        self._status(exit_code=3, finished_at=ENDED)

        self.driver._record_exit(self.container)

        self.assertEqual(3, self.container.exit_code)
        self.assertEqual(
            datetime.datetime(2027, 1, 1, 7, 40, 36, 123456),
            self.container.finished_at)

    def test_one_its_owner_stopped(self):
        self._status(exit_code=137, finished_at=ENDED)

        self.driver._record_exit_code(self.container)

        self.assertEqual(
            datetime.datetime(2027, 1, 1, 7, 40, 36, 123456),
            self.container.finished_at)

    def test_a_runtime_that_does_not_say_leaves_what_is_held(self):
        held = datetime.datetime(2027, 1, 1, 7, 0, 0)
        self.container.finished_at = held
        self._status(exit_code=3, finished_at=0)

        self.driver._record_exit(self.container)

        self.assertIs(held, self.container.finished_at)
