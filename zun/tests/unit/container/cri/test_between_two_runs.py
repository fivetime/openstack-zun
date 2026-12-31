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

"""What a container is called between two runs its restart policy gives it.

Docker calls it restarting, and the docker driver records that. The
runtime here knows only that it exited, and this driver said Stopped: an
owner who looked in the wait before the next run read a container that
had ended for good.
"""

from unittest import mock

from zun.common import consts
from zun.container.cri import driver as cri_driver
from zun.tests import base

STATE = cri_driver.api_pb2.ContainerState


class TestBetweenTwoRuns(base.TestCase):

    def setUp(self):
        super(TestBetweenTwoRuns, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()

    def _container(self, policy, code=3, detail=None, restarts=0,
                   kind=consts.TYPE_CONTAINER, status=consts.RUNNING):
        container = mock.Mock(
            uuid='u-1', container_id='c-1', status=status,
            container_type=kind, status_detail=detail, exit_code=None,
            restart_policy=policy, task_state=None, restart_count=restarts,
            healthcheck={'k8s_probe_state': {'restarts': restarts}})

        def record(c):
            if not c.status_detail:
                c.status_detail = 'exit:%d' % code
                c.exit_code = code
        self.record = mock.patch.object(
            self.driver, '_record_exit', side_effect=record)
        self.record.start()
        self.addCleanup(self.record.stop)
        return container

    def _seen(self, container, state=STATE.CONTAINER_EXITED):
        self.driver._populate_container_state(
            container, mock.Mock(state=state))
        return container.status

    def test_one_that_always_comes_back_is_restarting(self):
        container = self._container({'Name': 'always'})
        self.assertEqual(consts.RESTARTING, self._seen(container))

    def test_one_that_failed_with_retries_left_is_restarting(self):
        container = self._container(
            {'Name': 'on-failure', 'MaximumRetryCount': 2}, restarts=1)
        self.assertEqual(consts.RESTARTING, self._seen(container))

    def test_one_whose_retries_are_spent_is_stopped(self):
        container = self._container(
            {'Name': 'on-failure', 'MaximumRetryCount': 2}, restarts=2)
        self.assertEqual(consts.STOPPED, self._seen(container))

    def test_one_that_ended_well_under_on_failure_is_stopped(self):
        container = self._container({'Name': 'on-failure'}, code=0)
        self.assertEqual(consts.STOPPED, self._seen(container))

    def test_one_without_a_policy_is_stopped(self):
        for policy in (None, {}, {'Name': 'no'}):
            container = self._container(policy)
            self.assertEqual(consts.STOPPED, self._seen(container))

    def test_one_its_owner_stopped_is_stopped(self):
        container = self._container(
            {'Name': 'always'}, status=consts.STOPPED,
            detail=cri_driver.CriDriver.STOPPED_BY_OWNER)
        self.assertEqual(consts.STOPPED, self._seen(container))

    def test_an_exit_code_that_could_not_be_read_is_stopped(self):
        # on-failure does not restart what it cannot judge, so saying
        # restarting would be saying it for good.
        container = self._container({'Name': 'on-failure'})
        self.record.stop()
        with mock.patch.object(self.driver, '_record_exit'):
            self.assertEqual(consts.STOPPED, self._seen(container))
        self.record.start()

    def test_a_member_of_a_capsule_is_stopped_as_before(self):
        container = self._container(
            {'Name': 'always'}, kind=consts.TYPE_CAPSULE_CONTAINER)
        self.assertEqual(consts.STOPPED, self._seen(container))

    def test_the_next_run_being_made_is_still_restarting(self):
        # Made and not yet started: a look in that instant said Created.
        container = self._container(
            {'Name': 'always'}, status=consts.RESTARTING, detail='exit:3')
        self.assertEqual(
            consts.RESTARTING, self._seen(container, STATE.CONTAINER_CREATED))

    def test_one_never_started_is_created(self):
        container = self._container(
            {'Name': 'always'}, status=consts.CREATING)
        self.assertEqual(
            consts.CREATED, self._seen(container, STATE.CONTAINER_CREATED))
