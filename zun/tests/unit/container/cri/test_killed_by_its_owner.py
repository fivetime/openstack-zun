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

"""A container its owner killed is not brought back by its restart policy.

dockerd's kill tells the container's monitor to let the next exit be the
last, whatever the policy. The runtime here reports that exit like any
other -- EXITED, 137 -- and the policy kept in this driver brought the
container back: `docker kill` of one with `--restart always` did nothing
that lasted, and a client waiting for it to be gone waited for good
(portainer-test, zun-worker4).
"""

from unittest import mock

import grpc

from zun.common import consts
from zun.container.cri import driver as cri_driver
from zun.criapi import api_pb2
from zun.tests import base


class TestKilledByItsOwner(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.driver.task_stub = mock.Mock()
        self.container = mock.Mock(
            uuid='u-1', container_id='c-1', status=consts.RUNNING,
            container_type=consts.TYPE_CONTAINER, status_detail=None,
            exit_code=None, restart_policy={'Name': 'always'})
        self.exited = mock.patch.object(
            self.driver, '_exited_within', return_value=True)
        self.waited = self.exited.start()
        self.addCleanup(self.exited.stop)
        self.driver.runtime_stub.ContainerStatus.return_value = mock.Mock(
            status=mock.Mock(exit_code=137))

    def test_it_is_marked_as_stopped_by_its_owner(self):
        self.driver.kill(self.context, self.container, 'KILL')

        self.assertEqual(1, self.driver.task_stub.Kill.call_count)
        self.assertEqual(consts.STOPPED, self.container.status)
        self.assertEqual(self.driver.STOPPED_BY_OWNER,
                         self.container.status_detail)
        self.assertEqual(137, self.container.exit_code)
        self.assertFalse(self.driver.brings_back(self.container))

    def test_one_that_ended_as_the_signal_was_sent_is_the_owner_s_too(self):
        # The run ended by itself in the moment before: the task service
        # has no process to signal and says so. dockerd marks the
        # container as stopped by hand before it sends anything, so the
        # exit is the last there, and was not here (portainer-test,
        # 2026-12-31: 3 kills in 25 did nothing and were never answered).
        self.driver.task_stub.Kill.side_effect = grpc.RpcError('gone')
        self.driver.runtime_stub.ContainerStatus.return_value = mock.Mock(
            status=mock.Mock(state=api_pb2.CONTAINER_EXITED, exit_code=1))

        self.driver.kill(self.context, self.container, 'KILL')

        self.assertEqual(consts.STOPPED, self.container.status)
        self.assertEqual(self.driver.STOPPED_BY_OWNER,
                         self.container.status_detail)
        self.assertEqual(1, self.container.exit_code)

    def test_a_signal_that_fails_on_a_running_one_is_an_error(self):
        self.driver.task_stub.Kill.side_effect = grpc.RpcError('broken')
        self.driver.runtime_stub.ContainerStatus.return_value = mock.Mock(
            status=mock.Mock(state=api_pb2.CONTAINER_RUNNING, exit_code=0))

        self.assertRaises(grpc.RpcError, self.driver.kill,
                          self.context, self.container, 'KILL')
        self.assertIsNone(self.container.status_detail)

    def test_a_signal_to_be_handled_that_fails_is_an_error(self):
        self.driver.task_stub.Kill.side_effect = grpc.RpcError('gone')
        self.driver.runtime_stub.ContainerStatus.return_value = mock.Mock(
            status=mock.Mock(state=api_pb2.CONTAINER_EXITED, exit_code=1))

        self.assertRaises(grpc.RpcError, self.driver.kill,
                          self.context, self.container, 'HUP')
        self.assertIsNone(self.container.status_detail)

    def test_no_signal_named_is_a_kill(self):
        self.driver.kill(self.context, self.container, None)

        self.assertEqual(self.driver.STOPPED_BY_OWNER,
                         self.container.status_detail)

    def test_one_that_lives_on_is_left_running(self):
        # It has not ended within the wait, and is not said to have.
        self.waited.return_value = False

        self.driver.kill(self.context, self.container, 'TERM')

        self.assertEqual(consts.RUNNING, self.container.status)
        self.assertNotEqual(self.driver.STOPPED_BY_OWNER,
                            self.container.status_detail)

    def test_one_that_takes_its_time_to_end_ends_for_good(self):
        # dockerd lets the next exit be the last however long it is in
        # coming. Here the kill waited ten seconds, and an exit after
        # those was one of the container's own: an `always` container
        # that took twenty to obey a TERM was started again, and kept
        # its volumes (production, zun-worker4, 2027-01-02, 2 of 2).
        self.waited.return_value = False

        self.driver.kill(self.context, self.container, 'TERM')

        self.assertEqual(consts.RUNNING, self.container.status)
        self.assertEqual(self.driver.ENDS_WITH_ITS_NEXT_EXIT,
                         self.container.status_detail)
        self.assertFalse(self.driver.brings_back(self.container))

        # The exit, when the sync finds it, is its owner's.
        self.driver.runtime_stub.ContainerStatus.return_value = mock.Mock(
            status=mock.Mock(exit_code=0))
        self.driver._record_exit(self.container)

        self.assertEqual(self.driver.STOPPED_BY_OWNER,
                         self.container.status_detail)
        self.assertEqual(0, self.container.exit_code)

    def test_a_start_forgets_that_it_was_to_end(self):
        self.container.status_detail = self.driver.ENDS_WITH_ITS_NEXT_EXIT
        with mock.patch.object(self.driver, '_record_start'):
            self.driver._begins_a_run(self.container)

        self.assertIsNone(self.container.status_detail)
        self.assertTrue(self.driver.brings_back(self.container))

    def test_a_signal_that_does_not_end_a_process_is_not_waited_on(self):
        for name in ('HUP', 'USR1', '28'):
            self.driver.kill(self.context, self.container, name)

        self.waited.assert_not_called()
        self.assertEqual(consts.RUNNING, self.container.status)

    def test_a_member_of_a_capsule_is_only_signalled(self):
        self.container.container_type = consts.TYPE_CAPSULE_CONTAINER

        self.driver.kill(self.context, self.container, 'KILL')

        self.waited.assert_not_called()
        self.assertEqual(consts.RUNNING, self.container.status)

    def test_a_stop_with_a_signal_signals_once_and_stops(self):
        # stop() sends the asked-for signal itself and must not be
        # answered by the kill's own waiting and marking.
        with mock.patch.object(self.driver, '_before_it_is_stopped',
                               return_value=3, create=True), \
                mock.patch.object(self.driver, '_signal') as sent:
            try:
                self.driver.stop(self.context, self.container, 3,
                                 signal='TERM')
            except Exception:
                pass

        sent.assert_called_once_with(self.container, 'TERM')
