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

"""A container's restart policy, kept by this driver because the CRI has none.

Kubernetes keeps it in the kubelet, which watches container state and
recreates. Nothing here was doing that: `--restart always` reached the
record and nothing read it, so a container that died on a CRI host stayed
dead while the same request on a docker host came back.

"It died" and "it was stopped" look the same to the runtime: EXITED, with
a code. The difference is recorded where the stop happens -- stop() marks
the record -- so a stopped container carrying an exit code is one that
died. The sweep reads that mark rather than relying on having watched the
transition itself: a show usually sees the exit first and writes STOPPED
before the sweep loads the record. The decision is confirmed against a
fresh read under the lock the stop path takes.
"""

from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.compute import reasons
from zun.container.cri import driver as cri_driver
from zun.tests import base


class RestartOnExitTest(base.TestCase):

    def setUp(self):
        super(RestartOnExitTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        # The record as the sweep loaded it: found exited.
        self.container = mock.Mock(
            uuid='u-1', container_id='old-id', task_state=None,
            status=consts.STOPPED, status_detail='exit:1', exit_code=1,
            status_reason=None, healthcheck={})
        # A container of its own is its own sandbox owner: the sweep hands
        # the same object in both roles.
        self.capsule = self.container
        # The record as the database holds it now. A show usually sees the
        # exit before the sweep does and writes STOPPED, so that is the
        # ordinary shape; what matters is the mark, not the status.
        self.fresh = mock.Mock(status=consts.STOPPED, task_state=None,
                               status_detail='exit:1', healthcheck={})
        # The fresh read must be the any-type getter: the sweep hands this
        # method capsule members (TYPE_CAPSULE_CONTAINER), and the typed
        # Container.get_by_uuid cannot see those -- it raised
        # ContainerNotFound for every capsule member and the restart policy
        # silently never applied to capsules. This mock was on get_by_uuid
        # once, which is exactly how that stayed green.
        self._patch(mock.patch.object(
            cri_driver.objects.Container, 'get_container_any_type',
            return_value=self.fresh))
        self._patch(mock.patch.object(
            cri_driver.objects.Container, 'get_by_uuid',
            side_effect=exception.ContainerNotFound(container='u-1')))
        self._patch(mock.patch.object(cri_driver.lockutils, 'lock'))
        self.restarted = self._patch(mock.patch.object(
            self.driver, '_restart_exited'))
        self.capsule_restarted = self._patch(mock.patch.object(
            self.driver, '_restart_container', return_value=True))
        # The sandbox is normally still there -- a container dying inside a
        # healthy sandbox is the ordinary shape; the rebuild path is for a
        # sandbox that died too.
        self.sandbox_alive = self._patch(mock.patch.object(
            self.driver, '_sandbox_alive', return_value=True))
        self.rebuilt = self._patch(mock.patch.object(
            self.driver, '_rebuild_capsule'))
        self._patch(mock.patch.object(self.driver, '_record_start'))

    def _patch(self, patcher):
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def _policy(self, name, count=0):
        self.container.restart_policy = {'Name': name,
                                         'MaximumRetryCount': str(count)}

    def test_always_restarts_a_container_that_died(self):
        self._policy('always')

        self.assertTrue(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

        self.restarted.assert_called_once_with({}, self.container)
        self.capsule_restarted.assert_not_called()
        self.assertEqual(consts.RUNNING, self.container.status)
        self.assertIsNone(self.container.status_detail)
        self.assertEqual(
            1, self.container.healthcheck['k8s_probe_state']['restarts'])
        self.container.save.assert_called_once()

    def test_a_capsule_member_is_restarted_in_its_capsule(self):
        """The capsule owns the sandbox; the rebuild the probes use knows
        how to find it there."""
        self._policy('always')
        capsule = mock.Mock(uuid='cap-1', containers=[self.container])

        self.assertTrue(self.driver._restart_on_exit(
            {}, capsule, self.container))

        self.capsule_restarted.assert_called_once_with({}, capsule,
                                                       self.container)
        self.restarted.assert_not_called()

    def test_unless_stopped_is_always_here(self):
        """They differ only across a daemon restart, which has no
        equivalent on this driver; a stopped container never gets here."""
        self._policy('unless-stopped')

        self.assertTrue(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_no_policy_leaves_it_dead(self):
        self.container.restart_policy = None

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))
        self.restarted.assert_not_called()

    def test_the_no_policy_leaves_it_dead(self):
        self._policy('no')

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_on_failure_ignores_a_clean_exit(self):
        self._policy('on-failure')
        self.container.exit_code = 0

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_on_failure_restarts_a_failure(self):
        self._policy('on-failure')

        self.assertTrue(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_on_failure_stops_at_the_retry_count(self):
        """Two restarts used of two allowed: the third death is final."""
        self._policy('on-failure', count=2)
        self.container.healthcheck = {'k8s_probe_state': {'restarts': 2}}

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_spent_retries_are_said_once_on_the_record(self):
        """inspect can then say why it is not coming back; and the log is
        not told again every sweep for as long as it stays down."""
        self._policy('on-failure', count=2)
        self.container.healthcheck = {'k8s_probe_state': {'restarts': 2}}

        self.driver._restart_on_exit({}, self.capsule, self.container)
        self.driver._restart_on_exit({}, self.capsule, self.container)

        self.assertIn('used all 2', self.container.status_reason)
        self.assertIn('code 1', self.container.status_reason)
        self.container.save.assert_called_once()

    def test_on_failure_under_the_retry_count_restarts(self):
        self._policy('on-failure', count=2)
        self.container.healthcheck = {'k8s_probe_state': {'restarts': 1}}

        self.assertTrue(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_on_failure_zero_means_no_cap(self):
        self._policy('on-failure', count=0)
        self.container.healthcheck = {'k8s_probe_state': {'restarts': 50}}

        self.assertTrue(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_an_exit_whose_code_is_unknown_is_not_a_failure(self):
        """Restarting on an unknown code would loop on a runtime that
        cannot be asked."""
        self._policy('on-failure')
        self.container.exit_code = None

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_a_stop_that_landed_first_wins(self):
        """The owner stopped it since the sweep read the record."""
        self._policy('always')
        self.fresh.status_detail = cri_driver.CriDriver.STOPPED_BY_OWNER

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))
        self.restarted.assert_not_called()

    def test_an_operation_in_flight_wins(self):
        """A stop or delete holding the record owns what happens next."""
        self._policy('always')
        self.fresh.task_state = consts.CONTAINER_STOPPING

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_the_sweeps_own_copy_mid_operation_is_left_alone(self):
        self._policy('always')
        self.container.task_state = consts.CONTAINER_REBOOTING

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))
        self.restarted.assert_not_called()

    def test_a_start_that_landed_first_wins(self):
        """The owner started it themselves since the sweep read it."""
        self._policy('always')
        self.fresh.status = consts.RUNNING

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_a_delete_in_progress_wins(self):
        self._policy('always')
        self.fresh.status = consts.DELETING

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_a_record_that_is_gone_is_not_restarted(self):
        self._policy('always')
        cri_driver.objects.Container.get_container_any_type.side_effect = (
            exception.ContainerNotFound(container='u-1'))

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))

    def test_a_failed_restart_leaves_the_death_on_the_record(self):
        """Saying it restarted when it did not is the silent failure this
        exists to remove."""
        self._policy('always')
        self.restarted.side_effect = exception.ZunException('sandbox gone')

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.capsule, self.container))
        self.assertEqual(consts.STOPPED, self.container.status)
        self.assertEqual('exit:1', self.container.status_detail)


class OwnerStopIsMarkedTest(base.TestCase):
    """The runtime reports an owner's stop and a death the same way."""

    def setUp(self):
        super(OwnerStopIsMarkedTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()

    def test_stop_marks_the_record(self):
        container = mock.Mock(container_id='c-1', status=consts.RUNNING,
                              status_detail=None)

        self.driver.stop({}, container, timeout=5)

        self.assertEqual(consts.STOPPED, container.status)
        self.assertEqual(cri_driver.CriDriver.STOPPED_BY_OWNER,
                         container.status_detail)

    def test_the_mark_is_not_overwritten_by_the_exit_code(self):
        """SIGKILL's 137 would otherwise read as a crash."""
        container = mock.Mock(
            container_id='c-1',
            status_detail=cri_driver.CriDriver.STOPPED_BY_OWNER)

        self.driver._record_exit(container)

        self.driver.runtime_stub.ContainerStatus.assert_not_called()
        self.assertEqual(cri_driver.CriDriver.STOPPED_BY_OWNER,
                         container.status_detail)

    def test_the_mark_is_cleared_when_it_runs_again(self):
        container = mock.Mock(
            container_id='c-1', status=consts.STOPPED, started_at=None,
            status_detail=cri_driver.CriDriver.STOPPED_BY_OWNER)
        response = mock.Mock(
            state=cri_driver.api_pb2.ContainerState.CONTAINER_RUNNING)
        with mock.patch.object(self.driver, '_record_start'):
            self.driver._populate_container_state(container, response)

        self.assertEqual(consts.RUNNING, container.status)
        self.assertIsNone(container.status_detail)


class SandboxDeathTest(RestartOnExitTest):
    """A sandbox that died takes every container with it.

    The pod ceiling OOM-kills a gVisor sentry whose containers overran it; a
    VMM crashes. CreateContainer in a dead sandbox is refused, so restarting
    the one container would retry into the same refusal every sweep, forever
    -- measured, before the rebuild path existed. The rebuild keeps the
    capsule's Neutron port, so the pod keeps its address.
    """

    def setUp(self):
        super(SandboxDeathTest, self).setUp()
        self.member_capsule = mock.Mock(uuid='cap-1', container_id='sb-1',
                                        containers=[self.container])

    def _dies(self):
        """The sweep's part: it hands the capsule over and moves on."""
        self._policy('always')
        self.sandbox_alive.return_value = False
        with mock.patch.object(cri_driver.utils, 'spawn_worker') as spawn:
            self.assertFalse(self.driver._restart_on_exit(
                {}, self.member_capsule, self.container))
        return spawn

    def test_a_dead_sandbox_is_rebuilt_not_restarted_into(self):
        spawn = self._dies()

        spawn.assert_called_once_with(self.driver._rebuild_under_lock, {},
                                      'cap-1', None)
        self.rebuilt.assert_not_called()
        self.capsule_restarted.assert_not_called()
        self.assertEqual(consts.REBUILDING, self.member_capsule.status)
        self.member_capsule.save.assert_called_once()

    def _rebuild(self, capsule):
        with mock.patch.object(cri_driver.objects.Capsule, 'get_by_uuid',
                               return_value=capsule):
            self.driver._rebuild_under_lock({}, 'cap-1', None)

    def test_the_rebuild_works_on_a_copy_of_its_own(self):
        fresh = mock.Mock(status=consts.REBUILDING, task_state=None)
        self._rebuild(fresh)
        self.rebuilt.assert_called_once_with({}, fresh)

    def test_a_rebuild_finding_a_delete_leaves_it(self):
        fresh = mock.Mock(status=consts.REBUILDING,
                          task_state=consts.CONTAINER_DELETING)
        self._rebuild(fresh)
        self.rebuilt.assert_not_called()

    def test_a_rebuild_that_fails_goes_back_to_the_sweep(self):
        fresh = mock.Mock(status=consts.REBUILDING, task_state=None)
        self.rebuilt.side_effect = exception.ZunException('no network')
        self._rebuild(fresh)
        self.assertEqual(consts.STOPPED, fresh.status)
        fresh.save.assert_called_once()

    def test_a_rebuild_that_fails_tells_the_owner_why(self):
        # Written for the tenant already: passed on as it is.
        fresh = mock.Mock(status=consts.REBUILDING, task_state=None,
                          status_reason=None)
        self.rebuilt.side_effect = exception.VolumeNotPrepared(
            reasons.CERTIFICATE_REFUSED)
        self._rebuild(fresh)
        self.assertEqual(consts.STOPPED, fresh.status)
        self.assertEqual(reasons.CERTIFICATE_REFUSED, fresh.status_reason)

    def test_a_rebuild_that_fails_keeps_the_runtimes_words_to_the_log(self):
        fresh = mock.Mock(status=consts.REBUILDING, task_state=None,
                          status_reason=None)
        self.rebuilt.side_effect = exception.ZunException(
            'rpc error: failed to start sandbox: could not mount the NFS '
            'export 10.0.0.1:/volumes/x on /run/kata-containers/y')
        self._rebuild(fresh)
        self.assertEqual(reasons.EXPORT_NOT_MOUNTED, fresh.status_reason)

    def test_a_rebuild_that_fails_for_no_known_reason_says_so(self):
        fresh = mock.Mock(status=consts.REBUILDING, task_state=None,
                          status_reason=None)
        self.rebuilt.side_effect = exception.ZunException('/etc/x: no')
        self._rebuild(fresh)
        self.assertEqual(reasons.NOT_REBUILT, fresh.status_reason)

    def test_a_rebuild_that_fails_again_says_what_is_wrong_now(self):
        fresh = mock.Mock(status=consts.REBUILDING, task_state=None,
                          status_reason=reasons.CERTIFICATE_NOT_OBTAINED)
        self.rebuilt.side_effect = exception.VolumeNotPrepared(
            reasons.CERTIFICATE_REFUSED)
        self._rebuild(fresh)
        self.assertEqual(reasons.CERTIFICATE_REFUSED, fresh.status_reason)

    def test_a_rebuild_that_fails_the_same_way_again_is_not_an_error(self):
        # A share that is gone stays gone: the owner has the reason, and
        # an ERROR on every sweep for as long as it lasts tells no one
        # anything new.
        fresh = mock.Mock(status=consts.REBUILDING, task_state=None,
                          status_reason=reasons.CERTIFICATE_NOT_OBTAINED)
        self.rebuilt.side_effect = exception.VolumeNotPrepared(
            reasons.CERTIFICATE_NOT_OBTAINED)
        with mock.patch.object(cri_driver, 'LOG') as log:
            self._rebuild(fresh)
        log.error.assert_not_called()
        self.assertEqual(consts.STOPPED, fresh.status)

    def test_a_rebuild_that_fails_a_new_way_is_an_error(self):
        fresh = mock.Mock(status=consts.REBUILDING, task_state=None,
                          status_reason=None)
        self.rebuilt.side_effect = exception.VolumeNotPrepared(
            reasons.CERTIFICATE_NOT_OBTAINED)
        with mock.patch.object(cri_driver, 'LOG') as log:
            self._rebuild(fresh)
        log.error.assert_called_once()

    def test_a_dead_sandbox_keeps_its_reason_until_it_is_rebuilt(self):
        # Cleared as the rebuild began, the owner would see the reason go
        # and come back with every attempt.
        self.member_capsule.status_reason = reasons.EXPORT_NOT_MOUNTED
        self._dies()
        self.assertEqual(consts.REBUILDING, self.member_capsule.status)
        self.assertEqual(reasons.EXPORT_NOT_MOUNTED,
                         self.member_capsule.status_reason)

    def test_a_rebuild_stopped_by_a_delete_leaves_the_record_alone(self):
        fresh = mock.Mock(status=consts.REBUILDING, task_state=None)
        self.rebuilt.side_effect = exception.CapsuleCreateAbandoned(
            capsule='cap-1')
        self._rebuild(fresh)
        self.assertEqual(consts.REBUILDING, fresh.status)
        fresh.save.assert_not_called()

    def test_a_sidecar_does_not_ask_for_a_rebuild(self):
        # A finished pod stays finished: its main containers' policy decides.
        self._policy('always')
        self.sandbox_alive.return_value = False
        self.member_capsule.init_containers = [self.container]
        self.assertFalse(self.driver._restart_on_exit(
            {}, self.member_capsule, self.container))
        self.assertNotEqual(consts.REBUILDING, self.member_capsule.status)

    def test_a_live_sandbox_is_not_rebuilt(self):
        self._policy('always')

        self.assertTrue(self.driver._restart_on_exit(
            {}, self.member_capsule, self.container))

        self.rebuilt.assert_not_called()
        self.capsule_restarted.assert_called_once()

    def test_a_rebuild_that_fails_leaves_the_death_on_the_record(self):
        self._policy('always')
        self.sandbox_alive.return_value = False
        self.rebuilt.side_effect = exception.ZunException('no network')

        self.assertFalse(self.driver._restart_on_exit(
            {}, self.member_capsule, self.container))


class RebuiltCapsuleTest(base.TestCase):
    """What a rebuild that went through leaves on the record."""

    def setUp(self):
        super(RebuiltCapsuleTest, self).setUp()
        with mock.patch.object(cri_driver.CriDriver, '__init__',
                               return_value=None):
            self.driver = cri_driver.CriDriver()
        for name in ('_delete_sandbox', '_create_pod_sandbox',
                     '_run_init_members', '_stop_if_abandoned',
                     '_record_start'):
            patcher = mock.patch.object(self.driver, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(self.driver, '_create_container')
        self.create = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(
            cri_driver.objects.VolumeMapping, 'list_by_container',
            return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.member = mock.Mock(uuid='m-1', healthcheck={})
        self.capsule = mock.Mock(
            uuid='cap-1', container_id='sb-1', user_id='u', project_id='p',
            status=consts.REBUILDING, containers=[self.member],
            addresses={'net-1': [{'port': 'port-1'}]},
            status_reason=reasons.EXPORT_NOT_MOUNTED)

    def test_a_rebuilt_capsule_has_no_reason_left(self):
        saved = []
        self.capsule.save.side_effect = lambda c: saved.append(
            (self.capsule.status, self.capsule.status_reason))
        self.driver._rebuild_capsule({}, self.capsule)
        self.assertEqual((consts.RUNNING, None), saved[-1])
        # Until then it stands: nothing says the attempt will go through.
        self.assertEqual(reasons.EXPORT_NOT_MOUNTED, saved[0][1])

    def test_a_rebuild_failing_at_a_container_keeps_the_reason(self):
        self.create.side_effect = exception.ZunException('no')
        self.assertRaises(exception.ZunException,
                          self.driver._rebuild_capsule, {}, self.capsule)
        self.assertEqual(reasons.EXPORT_NOT_MOUNTED,
                         self.capsule.status_reason)
