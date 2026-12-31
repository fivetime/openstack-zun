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

"""What may be asked of a container between two runs of its restart policy.

It is a container that has exited, and whatever may be asked of a stopped
one may be asked of it: when the CRI driver began to say Restarting where
it had said Stopped, `docker rm -f` of a container that kept failing was
refused, which is the one thing its owner wants of it.
"""

from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.common import utils
from zun.tests import base


class TestBetweenTwoRuns(base.TestCase):

    def _asked(self, action, status=consts.RESTARTING):
        utils.validate_container_state(
            mock.Mock(uuid='u-1', status=status), action)

    def test_whatever_a_stopped_one_allows_it_allows(self):
        for action, states in utils.VALID_STATES.items():
            if consts.STOPPED in states and action not in ('delete',
                                                           'start'):
                self._asked(action)

    def test_it_is_removed_with_a_stop(self):
        self._asked('delete_after_stop')

    def test_it_is_not_removed_without_one(self):
        # docker: "container is restarting: stop the container before
        # removing or force remove".
        self.assertRaises(exception.InvalidStateException,
                          self._asked, 'delete')

    def test_what_a_stopped_one_refuses_it_refuses(self):
        for action in ('execute', 'pause', 'top', 'stats'):
            self.assertRaises(exception.InvalidStateException,
                              self._asked, action)

    def test_other_states_are_judged_as_before(self):
        self._asked('delete_after_stop', consts.STOPPED)
        self.assertRaises(exception.InvalidStateException,
                          self._asked, 'delete_after_stop', consts.PAUSED)
        self.assertRaises(exception.InvalidStateException,
                          self._asked, 'start', consts.RUNNING)
