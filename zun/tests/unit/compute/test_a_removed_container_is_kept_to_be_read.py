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

"""The record of a `--rm` container outlives it long enough to be read.

A container made to be removed when it ends is marked DELETED, and a
task that runs once a minute deletes the records so marked. Whoever
waits for the container reads what it returned from that record, by
asking again every so often. The task took a record however lately it
had been marked: when its turn fell within a second or two of the
container's end the record was gone before it was read, and `docker
run --rm` of a command that failed came back 0 -- four times in
ninety-four (production, 2026-12-24).
"""

import datetime
import threading
from unittest import mock

from oslo_utils import timeutils

from zun.common import consts
from zun.compute import manager
from zun import objects
from zun.tests import base


class TestTheRecordOfARemovedContainer(base.TestCase):

    def _run(self, *ages):
        compute = manager.Manager.__new__(manager.Manager)
        compute.host = 'node'
        now = timeutils.utcnow(with_timezone=True)
        marked = [mock.Mock(
            name='c%d' % n,
            updated_at=(None if age is None
                        else now - datetime.timedelta(seconds=age)),
            created_at=now - datetime.timedelta(seconds=3600))
            for n, age in enumerate(ages)]
        with mock.patch.object(objects.Container, 'list',
                               return_value=marked), \
                mock.patch.object(compute, 'container_delete') as delete:
            compute.delete_unused_containers(mock.sentinel.context)
        return marked, [call.args[1] for call in delete.call_args_list]

    def test_one_just_marked_is_left_for_the_next_turn(self):
        marked, deleted = self._run(1)
        self.assertEqual([], deleted)

    def test_one_marked_a_while_ago_is_deleted(self):
        marked, deleted = self._run(manager.Manager._REMOVED_KEPT_FOR + 5)
        self.assertEqual(marked, deleted)

    def test_each_by_its_own_age(self):
        marked, deleted = self._run(
            2, manager.Manager._REMOVED_KEPT_FOR + 60, 0)
        self.assertEqual([marked[1]], deleted)

    def test_one_never_written_since_it_was_made_goes_by_that(self):
        marked, deleted = self._run(None)
        self.assertEqual(marked, deleted)

    def test_says_whether_any_was_left_for_later(self):
        for ages, left in (((1,), True), ((300,), False), ((), False),
                           ((300, 1), True)):
            compute = manager.Manager.__new__(manager.Manager)
            compute.host = 'node'
            now = timeutils.utcnow(with_timezone=True)
            marked = [mock.Mock(
                updated_at=now - datetime.timedelta(seconds=age))
                for age in ages]
            with mock.patch.object(objects.Container, 'list',
                                   return_value=marked), \
                    mock.patch.object(compute, 'container_delete'):
                self.assertEqual(left, compute.delete_unused_containers(
                    mock.sentinel.context))


class TestItsTurnComesSoon(base.TestCase):
    """The record goes when it has been kept, not up to a minute later.

    It counts against the quota for as long as it is there. The task that
    deletes it comes by once a minute, which made of twenty seconds up to
    eighty.
    """

    def setUp(self):
        super().setUp()
        self.compute = manager.Manager.__new__(manager.Manager)
        self.compute._collecting = False
        self.compute._collecting_lock = threading.Lock()
        self.compute._volumes_released = {}
        self.waiting = []
        patcher = mock.patch.object(
            manager.utils, 'spawn_worker',
            side_effect=lambda f, *a: self.waiting.append(f))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(manager.time, 'sleep')
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_deleted_a_moment_after_it_has_been_kept(self):
        self.compute._collect_removed_soon()
        with mock.patch.object(self.compute, 'delete_unused_containers',
                               return_value=False) as delete:
            self.waiting.pop()()

        self.assertGreater(self.sleep.call_args[0][0],
                           manager.Manager._REMOVED_KEPT_FOR)
        self.assertLess(self.sleep.call_args[0][0], 30)
        self.assertTrue(delete.call_args[0][0].is_admin)
        self.assertTrue(delete.call_args[0][0].all_projects)
        self.assertEqual([], self.waiting)

    def test_many_that_end_together_have_one_wait(self):
        for _ in range(50):
            self.compute._collect_removed_soon()
        self.assertEqual(1, len(self.waiting))

    def test_one_left_for_later_is_waited_for_again(self):
        self.compute._collect_removed_soon()
        with mock.patch.object(self.compute, 'delete_unused_containers',
                               return_value=True):
            self.waiting.pop()()
        self.assertEqual(1, len(self.waiting))

    def test_a_failure_does_not_end_it_for_good(self):
        self.compute._collect_removed_soon()
        with mock.patch.object(self.compute, 'delete_unused_containers',
                               side_effect=RuntimeError):
            self.waiting.pop()()
        self.assertEqual([], self.waiting)
        self.compute._collect_removed_soon()
        self.assertEqual(1, len(self.waiting))

    def test_asked_for_when_the_runtime_removed_one(self):
        container = objects.Container(uuid='u', auto_remove=True,
                                      status=consts.DELETED)
        with mock.patch.object(manager.utils, 'spawn_n'):
            for _ in range(3):
                self.compute.release_volumes_of_removed(None, container)
        self.assertEqual(1, len(self.waiting))
