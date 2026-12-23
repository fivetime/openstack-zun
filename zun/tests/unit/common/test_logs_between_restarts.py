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

"""The logs of a container between two restarts can be read.

Which is when they are wanted: a container that keeps coming back is
asked why, and what it last wrote is the answer. docker gives them;
here the state was not among those logs are given in, and the answer
was "Cannot logs container ... in Restarting state" (production,
2026-12-23).
"""

from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.common import utils
from zun.tests import base


class TestLogsBetweenRestarts(base.TestCase):

    def test_they_are_given(self):
        utils.validate_container_state(
            mock.Mock(status=consts.RESTARTING, uuid='c'), 'logs')

    def test_what_needs_it_running_is_still_refused(self):
        for action in ('execute', 'attach', 'top', 'stats'):
            self.assertRaises(
                exception.InvalidStateException,
                utils.validate_container_state,
                mock.Mock(status=consts.RESTARTING, uuid='c'), action)
