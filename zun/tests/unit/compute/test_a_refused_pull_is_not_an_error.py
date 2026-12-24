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

"""A pull that was refused is not an error of the node's.

An image over the quota for one, an image the container's disk cannot
hold, a pull the node had no room for: each is an answer, written for
the tenant and put on the container. In the node's log each was three
errors with a stack apiece -- as unexpected, at the release of the
allocation, and as unhandled in the task -- so that a tenant who asked
for too small a disk read, to whoever counts errors, as a node that
was failing (testbed, 2026-12-24).
"""

from unittest import mock

from zun.common import exception
from zun.common import utils
from zun.compute import manager
from zun.tests import base

REFUSED = exception.ImageLargerThanDisk(size=3.4, disk=1, least=4)


class TestSaid(base.TestCase):

    def test_a_refusal_is_said_without_a_stack(self):
        with mock.patch.object(manager.LOG, 'exception') as stack, \
                mock.patch.object(manager.LOG, 'info') as said:
            manager.Manager._say_not_created('Unexpected exception: %s',
                                             REFUSED)
        stack.assert_not_called()
        said.assert_called_once_with('Unexpected exception: %s',
                                     str(REFUSED))

    def test_anything_else_keeps_its_stack(self):
        error = ValueError('no')
        with mock.patch.object(manager.LOG, 'exception') as stack:
            manager.Manager._say_not_created('Unexpected exception: %s',
                                             error)
        stack.assert_called_once_with('Unexpected exception: %s', 'no')


class TestTheTask(base.TestCase):

    def _create(self, error):
        compute = manager.Manager.__new__(manager.Manager)
        container = mock.Mock(uuid='u', init_containers=None)
        with mock.patch.object(utils, 'spawn_n',
                               side_effect=lambda f: f()), \
                mock.patch.object(utils, 'FinishAction'), \
                mock.patch.object(compute, '_wait_for_volumes_available'), \
                mock.patch.object(compute, '_attach_volumes'), \
                mock.patch.object(compute, '_check_support_disk_quota'), \
                mock.patch.object(compute, '_do_container_create',
                                  side_effect=error):
            compute.container_create(None, None, [], [], container, False)

    def test_a_refusal_ends_it_quietly(self):
        self._create(REFUSED)

    def test_anything_else_is_the_task_s_to_report(self):
        self.assertRaises(ValueError, self._create, ValueError('no'))


class TestTheStart(base.TestCase):
    """A stopped container is made again from its image by the start.

    Its tag may name a larger image by then, and the start is refused for
    it as a create would be (testbed, 2026-12-24: five lines of ERROR and
    a stack for each such start).
    """

    def _start(self, error):
        compute = manager.Manager.__new__(manager.Manager)
        container = mock.Mock(uuid='u')
        with mock.patch.object(utils, 'spawn_n',
                               side_effect=lambda f: f()), \
                mock.patch.object(utils, 'FinishAction') as action, \
                mock.patch.object(compute, '_caught_up',
                                  return_value=True), \
                mock.patch.object(compute, '_do_container_start',
                                  side_effect=error):
            compute.container_start(None, container)
        return action

    def test_a_refusal_ends_it_quietly(self):
        action = self._start(REFUSED)

        # And the action still ends as one that failed, which is how
        # whoever asked for the start learns that it did.
        left_with = action.return_value.__exit__.call_args[0]
        self.assertIs(exception.ImageLargerThanDisk, left_with[0])

    def test_anything_else_is_the_task_s_to_report(self):
        self.assertRaises(ValueError, self._start, ValueError('no'))

    def test_the_refusal_is_said_without_a_stack(self):
        compute = manager.Manager.__new__(manager.Manager)
        compute.host = 'node'
        compute.driver = mock.Mock()
        compute.driver.start.side_effect = REFUSED
        container = mock.Mock(uuid='u', task_state='starting')
        start = manager.Manager._do_container_start
        start = getattr(start, '__wrapped__', start)
        with mock.patch.object(manager.notifications, 'lifecycle'), \
                mock.patch.object(compute, '_attach_volumes_at_start'), \
                mock.patch.object(compute, '_fail_container') as failed, \
                mock.patch.object(manager.LOG, 'exception') as stack, \
                mock.patch.object(manager.LOG, 'info') as said:
            self.assertRaises(exception.ImageLargerThanDisk, start,
                              compute, None, container)
        stack.assert_not_called()
        said.assert_called_once_with('Unexpected exception: %s',
                                     str(REFUSED))
        failed.assert_called_once()
