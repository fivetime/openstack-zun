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

from unittest import mock

from zun.common import consts
from zun.compute import manager
from zun.compute import reasons
import zun.conf
from zun import objects
from zun.tests.unit.db import base
from zun.tests.unit.db import utils


class ResumeCapsuleDeleteTest(base.DbTestCase):
    """A delete the caller has its answer for must survive a restart."""

    def setUp(self):
        super().setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        with mock.patch(
                'zun.scheduler.client.report.SchedulerReportClient'):
            self.manager = manager.Manager()
        self.manager.capsule_driver = mock.Mock()
        self.capsule = objects.Capsule(
            self.context, **utils.get_test_container())
        p = mock.patch.object(objects.Capsule, 'list_by_host',
                              return_value=[self.capsule])
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(self.manager, 'container_delete')
        self.delete = p.start()
        self.addCleanup(p.stop)

    def test_one_being_moved_to_another_host_is_left_to_it(self):
        # Picked up here it would be undone here, addresses and all.
        self.capsule.status = consts.REBUILDING
        self.capsule.container_id = None

        with mock.patch('zun.db.api.taken_from',
                        return_value={self.capsule.uuid}):
            self.manager._resume_capsules(self.context)

        self.manager.capsule_driver.resume_capsule.assert_not_called()
        self.delete.assert_not_called()

    def test_not_knowing_what_is_being_moved_nothing_is_resumed(self):
        self.capsule.status = consts.REBUILDING

        with mock.patch('zun.db.api.taken_from', side_effect=RuntimeError):
            self.manager._resume_capsules(self.context)

        self.manager.capsule_driver.resume_capsule.assert_not_called()

    def test_a_delete_under_way_is_finished(self):
        self.capsule.status = consts.STOPPED
        self.capsule.task_state = consts.CONTAINER_DELETING

        self.manager._resume_capsules(self.context)

        self.delete.assert_called_once_with(self.context, self.capsule,
                                            force=True)
        self.manager.capsule_driver.resume_capsule.assert_not_called()

    def test_a_capsule_marked_deleting_is_finished(self):
        self.capsule.status = consts.DELETING
        self.capsule.task_state = None

        self.manager._resume_capsules(self.context)

        self.delete.assert_called_once_with(self.context, self.capsule,
                                            force=True)

    def test_a_running_capsule_is_left_alone(self):
        self.capsule.status = consts.RUNNING
        self.capsule.task_state = None

        self.manager._resume_capsules(self.context)

        self.delete.assert_not_called()

    def test_one_that_fails_does_not_stop_the_next(self):
        self.capsule.status = consts.DELETING
        self.delete.side_effect = RuntimeError('pool full')

        self.manager._resume_capsules(self.context)

        self.delete.assert_called_once()

    def test_one_caught_before_its_sandbox_can_be_tried_again(self):
        # kubezun makes a pod anew for this sentence, and for no other of a
        # capsule that was never created.
        self.capsule.status = consts.CREATING
        self.capsule.task_state = consts.CONTAINER_CREATING
        self.manager.capsule_driver.resume_capsule.return_value = False
        with mock.patch.object(self.manager, '_fail_container') as fail:
            self.manager._resume_capsules(self.context)
        fail.assert_called_once_with(
            self.context, self.capsule, reasons.SANDBOX_NOT_STARTED,
            unset_host=True)
