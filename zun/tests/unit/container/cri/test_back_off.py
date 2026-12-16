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

"""How long a capsule's container waits before it is restarted.

kubelet's rule: a container that keeps ending waits 10 seconds after the end
of its last run, then 20, and so on to 5 minutes, and starts over after a run
that lasted 10 minutes. A liveness probe that kept failing had its container
restarted every few seconds, sixty times in three minutes.
"""

import contextlib
from unittest import mock

from zun.common import consts
from zun.container.cri import driver as cri_driver
from zun.criapi import api_pb2
from zun.tests import base


class _OneMember(base.TestCase):
    """One member of a capsule, its runtime and its clock."""

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.now = 10000.0
        self.run = 1
        self.run_started = self.now
        self.ended = {}
        self.exit_code = 137
        self.starts = []
        self.driver.runtime_stub = mock.Mock()
        self.driver.runtime_stub.StopContainer.side_effect = (
            lambda request: self._end(request.container_id))
        self.driver.runtime_stub.ContainerStatus.side_effect = self._status
        self._patch(mock.patch.object(cri_driver.time, 'time',
                                      lambda: self.now))
        self._patch(mock.patch.object(cri_driver.lockutils, 'lock',
                                      lambda *a, **k:
                                      contextlib.nullcontext()))
        self._patch(mock.patch.object(
            cri_driver.objects.VolumeMapping, 'list_by_container',
            return_value=[]))
        self._patch(mock.patch.object(self.driver, '_sandbox_alive',
                                      return_value=True))
        self.create = self._patch(mock.patch.object(
            self.driver, '_create_container', side_effect=self._create))
        # One object for the row and for what is worked on: what is saved is
        # what is read back.
        self.member = mock.Mock(
            uuid='member-1', container_id='run-1', task_state=None,
            status=consts.RUNNING, status_detail=None, exit_code=None,
            started_at=None, created_at=None,
            restart_policy={'Name': 'always'},
            healthcheck={})
        self.capsule = mock.Mock(uuid='capsule-1', status=consts.RUNNING,
                                 task_state=None, containers=[self.member],
                                 init_containers=[])
        self._patch(mock.patch.object(
            cri_driver.objects.Container, 'get_container_any_type',
            side_effect=lambda ctx, uuid: {
                'member-1': self.member, 'capsule-1': self.capsule}[uuid]))

    def _patch(self, patcher):
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def _end(self, container_id):
        self.ended.setdefault(container_id, self.now)

    def _status(self, request):
        ended = self.ended.get(request.container_id)
        return api_pb2.ContainerStatusResponse(
            status=api_pb2.ContainerStatus(
                started_at=int(self.run_started * 1e9),
                finished_at=int((ended or 0) * 1e9),
                exit_code=self.exit_code if ended else 0,
                reason='Error' if ended else ''))

    def _create(self, context, capsule, container, volumes, **kwargs):
        self.run += 1
        self.run_started = self.now
        self.starts.append(self.now)
        container.container_id = 'run-%d' % self.run

    def _record(self):
        return self.member.healthcheck['k8s_restart']


class BackOffTest(_OneMember):

    def _probe_fails(self, kind='liveness'):
        self.assertEqual(consts.RUNNING, self.member.status)
        return self.driver._restart_for_probe(
            self.context, self.capsule, self.member, kind)

    def _exits(self):
        """The container ends by itself and the sync sees it."""
        self._end(self.member.container_id)
        self.member.status = consts.STOPPED
        self.member.status_detail = 'exit:%d' % self.exit_code
        return self.driver._restart_on_exit(self.context, self.capsule,
                                            self.member)

    def _wait_out(self):
        """Look every second until it runs again; how long that took."""
        since = self.now
        while self.member.status != consts.RUNNING:
            self.now += 1
            self.assertLess(self.now - since, 1000)
            self.driver._end_back_offs(self.context, self.capsule)
        return self.now - since

    def test_a_container_that_keeps_exiting_waits_longer_each_time(self):
        self.assertTrue(self._exits())
        waits = []
        for _ in range(7):
            self.now += 1
            self.assertFalse(self._exits())
            waits.append(self._wait_out())
        self.assertEqual([10, 20, 40, 80, 160, 300, 300], waits)

    def test_a_failing_probe_is_waited_for_too(self):
        waits = []
        for _ in range(8):
            self.now += 5
            self.assertTrue(self._probe_fails())
            waits.append(self._wait_out())
        # The first two as kubelet: there is no earlier run to judge by,
        # and then no wait set yet.
        self.assertEqual([0, 0, 10, 20, 40, 80, 160, 300], waits)

    def test_a_good_run_starts_it_over(self):
        self._exits()
        for _ in range(3):
            self.now += 1
            self._exits()
            self._wait_out()
        self.assertEqual(80, self._record()['back_off'])
        self.now += 601
        self.assertTrue(self._exits())
        self.assertEqual(10, self._record()['back_off'])

    def test_what_is_on_record_while_it_waits(self):
        for _ in range(2):
            self.now += 5
            self._probe_fails()
        self.now += 5
        self._probe_fails()
        self.assertEqual(consts.STOPPED, self.member.status)
        self.assertEqual('exit:137', self.member.status_detail)
        record = self._record()
        self.assertEqual(10, record['back_off'])
        self.assertEqual(self.now + 10, record['back_off_until'])
        self.assertEqual(
            {'container_id': 'run-3', 'exit_code': 137, 'reason': 'Error',
             'started_at': self.now - 5, 'finished_at': self.now,
             'probe': 'liveness'}, record['last_termination'])
        # The tally moves when it is restarted, and names the probe.
        state = self.member.healthcheck['k8s_probe_state']
        self.assertEqual(2, state['restarts'])
        self._wait_out()
        state = self.member.healthcheck['k8s_probe_state']
        self.assertEqual(3, state['restarts'])
        self.assertEqual('liveness', state['last_restart_probe'])

    def test_the_capsule_runs_again_with_its_member(self):
        self._exits()
        self._exits()
        self.capsule.status = consts.STOPPED
        self._wait_out()
        self.assertEqual(consts.RUNNING, self.capsule.status)
        self.capsule.save.assert_called()

    def test_not_while_the_capsule_is_being_deleted(self):
        self._exits()
        self._exits()
        self.capsule.task_state = consts.CONTAINER_DELETING
        self.now += 60
        starts = len(self.starts)
        self.driver._end_back_offs(self.context, self.capsule)
        self.assertEqual(starts, len(self.starts))

    def test_a_restart_that_fails_is_not_tried_at_once(self):
        self.create.side_effect = Exception('no registry')
        self.assertFalse(self._exits())
        self.assertFalse(self._exits())
        tries = []
        for _ in range(200):
            self.now += 1
            before = self.create.call_count
            self.driver._end_back_offs(self.context, self.capsule)
            if self.create.call_count > before:
                tries.append(self.now - 10000.0)
        self.assertEqual([10, 20, 40, 80, 160], tries)

    def test_a_probe_does_not_restart_what_is_never_restarted(self):
        self.member.restart_policy = {'Name': 'no'}
        self.assertTrue(self._probe_fails())
        self.assertEqual(consts.STOPPED, self.member.status)
        self.assertEqual('exit:137', self.member.status_detail)
        self.assertNotIn('back_off_until', self._record())
        self.now += 1000
        self.driver._end_back_offs(self.context, self.capsule)
        self.assertEqual([], self.starts)

    def test_a_probe_kill_clears_readiness(self):
        self.member.healthcheck = {
            'k8s_probes': {'livenessProbe': {'failureThreshold': 1}},
            'k8s_probe_state': {'ready': True, 'restarts': 4},
            'k8s_restart': {'back_off': 40, 'back_off_at': self.now - 5,
                            'last_termination': {
                                'finished_at': self.now - 6}}}
        with mock.patch.object(self.driver, '_run_probe',
                               return_value=False):
            self.driver._check_probes(self.context, self.capsule,
                                      self.member)
        state = self.member.healthcheck['k8s_probe_state']
        self.assertEqual(consts.STOPPED, self.member.status)
        self.assertEqual(4, state['restarts'])
        self.assertNotIn('ready', state)
        self.assertNotIn('last_restart_probe', state)
        self.assertEqual(1, state['liveness_failed_total'])


class NoticedExitTest(_OneMember):
    """A container that ends by itself is seen on the probes' clock.

    The state sync looks once a minute, and needed two looks: the first only
    wrote the exit down. A container was back after two minutes where kubelet
    has it back at once.
    """

    def setUp(self):
        super().setUp()
        self.driver.runtime_stub.ListContainers.side_effect = (
            lambda request: api_pb2.ListContainersResponse(containers=[
                api_pb2.Container(id=i) for i in self.ended]))

    def _tick(self, seconds=2):
        self.now += seconds
        self.driver.check_probes(self.context, [self.capsule])

    def _crash(self):
        self._end(self.member.container_id)

    def test_back_at_once_and_then_after_its_wait(self):
        self._crash()
        self._tick()
        self.assertEqual([10002.0], self.starts)
        self.assertEqual(consts.RUNNING, self.member.status)
        self._crash()
        self._tick()
        # Told from the first look, not once the wait is over.
        self.assertEqual(consts.STOPPED, self.member.status)
        self.assertEqual('exit:137', self.member.status_detail)
        self.assertEqual(10012.0, self._record()['back_off_until'])
        for _ in range(4):
            self._tick()
        self.assertEqual([10002.0, 10012.0], self.starts)

    def test_a_clean_end_under_on_failure_is_only_recorded(self):
        self.member.restart_policy = {'Name': 'on-failure'}
        self.exit_code = 0
        self._crash()
        self._tick()
        self.assertEqual([], self.starts)
        self.assertEqual('exit:0', self.member.status_detail)

    def test_not_what_someone_else_has_in_hand(self):
        self._crash()
        for holder in (self.member, self.capsule):
            holder.task_state = consts.CONTAINER_DELETING
            self._tick()
            self.assertEqual(consts.RUNNING, self.member.status)
            holder.task_state = None
        self.assertEqual([], self.starts)

    def test_a_new_run_proves_itself_again(self):
        self.member.healthcheck = {'k8s_probe_state': {
            'ready': True, 'startup_passed': True, 'liveness_next': 5.0,
            'restarts': 2, 'liveness_failed_total': 7}}
        self._crash()
        self._tick()
        self.assertEqual(
            {'restarts': 3, 'liveness_failed_total': 7},
            self.member.healthcheck['k8s_probe_state'])

    def test_the_other_members_keep_their_probes(self):
        other = mock.Mock(uuid='member-2', container_id='other',
                          status=consts.RUNNING, healthcheck={},
                          status_detail=None)
        self.capsule.containers.append(other)
        self._crash()
        self._tick()
        self._crash()
        self._tick()
        self.assertEqual(consts.STOPPED, self.member.status)
        # As the sync leaves a capsule with a member down.
        self.capsule.status = consts.STOPPED
        with mock.patch.object(self.driver, '_check_probes') as check:
            self._tick()
        check.assert_called_once_with(self.context, self.capsule, other)

    def test_a_sidecar_is_not_restarted_once_the_pod_is_done(self):
        self.member.status = consts.STOPPED
        self.member.status_detail = 'exit:0'
        self.member.exit_code = 0
        self.member.restart_policy = {'Name': 'on-failure'}
        sidecar = mock.Mock(
            uuid='member-1', container_id='side', status=consts.RUNNING,
            status_detail=None, restart_policy={'Name': 'always'},
            healthcheck={}, task_state=None)
        self.capsule.init_containers = [sidecar]
        self._end('side')
        self._tick()
        self.assertEqual([], self.starts)

    def test_a_runtime_that_does_not_answer_stops_nothing(self):
        self.driver.runtime_stub.ListContainers.side_effect = (
            Exception('gone'))
        with mock.patch.object(self.driver, '_check_probes') as check:
            self._tick()
        check.assert_called_once()
