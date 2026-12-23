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

"""What the node does for a capsule that has finished.

The driver takes the sandbox and the address; the volumes, the share
of the node and the claim in placement are this service's to give
back. The record stays, marked, for the logs and the exit codes.
"""

from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.compute import compute_node_tracker
from zun.compute import manager
from zun import objects
from zun.tests import base


class ReleaseTest(base.TestCase):

    def setUp(self):
        super().setUp()
        self.manager = manager.Manager.__new__(manager.Manager)
        self.manager.host = 'node-1'
        self.driver = mock.Mock()
        self.driver.is_released.side_effect = (
            lambda c: c.status_detail == consts.CAPSULE_RELEASED)
        self.driver.finished.return_value = True
        self.manager.capsule_driver = self.driver
        self.capsule = mock.Mock(spec=objects.Capsule, uuid='c-1',
                                 host='node-1', task_state=None,
                                 status=consts.STOPPED, status_detail=None)
        self.order = mock.Mock()
        self.driver.release_finished = self.order.sandbox
        self.capsule.save = self.order.save
        for name, target in (
                ('_detach_volumes', self.order.volumes),
                ('_release_allocation', self.order.allocation),
                ('_get_resource_tracker', mock.Mock(
                    return_value=self.order.tracker))):
            patch = mock.patch.object(self.manager, name, target)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(objects.Capsule, 'get_by_uuid',
                                  return_value=self.capsule)
        self.get = patch.start()
        self.addCleanup(patch.stop)
        # The worker's work, done where the test can see it.
        patch = mock.patch.object(
            manager.utils, 'spawn_worker',
            side_effect=lambda work, *args: work(*args))
        self.spawn = patch.start()
        self.addCleanup(patch.stop)

    def _sweep(self):
        self.manager._release_capsules_that_finished(
            mock.sentinel.context, [self.capsule])

    def test_everything_goes_and_the_record_is_marked(self):
        self._sweep()

        self.assertEqual(
            ['sandbox', 'volumes', 'save',
             'tracker.remove_usage_from_container', 'allocation'],
            [call[0] for call in self.order.mock_calls])
        self.assertEqual(consts.CAPSULE_RELEASED,
                         self.capsule.status_detail)
        self.assertEqual(consts.STOPPED, self.capsule.status)

    def test_one_released_is_not_released_again(self):
        self.capsule.status_detail = consts.CAPSULE_RELEASED

        self._sweep()

        self.assertEqual([], self.order.mock_calls)

    def test_one_not_finished_is_left(self):
        self.driver.finished.return_value = False

        self._sweep()

        self.assertEqual([], self.order.mock_calls)

    def test_one_with_an_operation_under_way_is_left(self):
        self.capsule.task_state = consts.CONTAINER_DELETING

        self._sweep()

        self.assertEqual([], self.order.mock_calls)

    def test_one_deleted_meanwhile_is_left(self):
        self.get.side_effect = exception.ContainerNotFound(container='c-1')

        self._sweep()

        self.assertEqual([], self.order.mock_calls)

    def test_volumes_that_would_not_go_leave_it_unmarked_for_next_time(self):
        self.order.volumes.side_effect = exception.ZunException('busy')

        self._sweep()

        self.assertIsNone(self.capsule.status_detail)
        self.order.save.assert_not_called()
        self.order.allocation.assert_not_called()

    def test_one_that_fails_does_not_stop_the_others(self):
        other = mock.Mock(spec=objects.Capsule, uuid='c-2', host='node-1',
                          task_state=None, status=consts.STOPPED,
                          status_detail=None)
        self.get.side_effect = [exception.ZunException('x'), other]

        self.manager._release_capsules_that_finished(
            mock.sentinel.context, [self.capsule, other])

        self.assertEqual(consts.CAPSULE_RELEASED, other.status_detail)

    def test_it_is_not_done_on_the_sweep(self):
        self.spawn.side_effect = None

        self._sweep()

        self.spawn.assert_called_once_with(
            self.manager._release_finished_capsule, mock.sentinel.context,
            'c-1')
        self.assertEqual([], self.order.mock_calls)

    def test_one_being_released_is_not_started_on_again(self):
        self.spawn.side_effect = None

        self._sweep()
        self._sweep()

        self.assertEqual(1, self.spawn.call_count)

    def test_one_that_failed_may_be_tried_at_the_next_sweep(self):
        self.order.volumes.side_effect = exception.ZunException('busy')

        self._sweep()
        self._sweep()

        self.assertEqual(2, self.order.sandbox.call_count)

    def test_a_driver_with_no_such_thing_is_not_asked(self):
        self.manager.capsule_driver = object()

        self._sweep()

        self.assertEqual([], self.order.mock_calls)


class UsageTest(base.TestCase):

    def test_one_released_takes_no_share_of_the_node(self):
        tracker = compute_node_tracker.ComputeNodeTracker.__new__(
            compute_node_tracker.ComputeNodeTracker)
        tracker.tracked_containers = {}
        tracker.compute_node = mock.Mock(mem_total=1000)
        released = mock.Mock(spec=objects.Capsule, uuid='c-1',
                             status_detail=consts.CAPSULE_RELEASED)
        kept = mock.Mock(spec=objects.Capsule, uuid='c-2',
                         status_detail=None)

        with mock.patch.object(tracker,
                               '_update_usage_from_container') as one:
            tracker._update_usage_from_containers(
                mock.sentinel.context, [released, kept])

        one.assert_called_once_with(mock.sentinel.context, kept)
