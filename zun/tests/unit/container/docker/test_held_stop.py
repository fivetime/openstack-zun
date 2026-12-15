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

"""A container holding a passed-through volume is never killed by dockerd.

dockerd follows a SIGKILL it sends with a SIGKILL to the VMM ten seconds
later, and the guest's unwritten data on the volume goes with the VM.
Measured: 50 MiB lost on `docker rm -f` and on `docker stop -t 300`.
"""

from unittest import mock

from zun.container.docker import held_stop
from zun.tests import base


class FakeDocker(object):
    """dockerd as far as ending a container goes.

    The container ends `ends_after` seconds after the event that ends it:
    a signal it does not ignore, or a kill through containerd.
    """

    def __init__(self, clock, ignores=('SIGTERM',), ends_after=0,
                 stop_signal=None):
        self.clock = clock
        self.ignores = set(ignores)
        self.ends_after = ends_after
        self.stop_signal = stop_signal
        self.ends_at = None
        self.kills = []
        self.paused = False
        self.calls = []
        # Whether dockerd cancelled the restart manager: for the stop
        # signal only, or for any signal when there is none.
        self.cancelled = False

    def running(self):
        return self.ends_at is None or self.clock.now < self.ends_at

    def inspect_container(self, container_id):
        return {'State': {'Running': self.running(),
                          'Paused': self.paused and self.running()},
                'Config': {'StopSignal': self.stop_signal}}

    def unpause(self, container_id):
        self.calls.append('unpause')
        self.paused = False

    def kill(self, container_id, signal=None):
        self.calls.append(signal)
        if not self.running():
            raise RuntimeError('Container %s is not running' % container_id)
        self.kills.append(signal)
        if signal is None or self.stop_signal in (None, signal):
            self.cancelled = True
        if signal is not None and self.paused:
            # dockerd thaws only for the stop signal; the rest wait frozen.
            return
        if signal in ('SIGCONT',) or signal in self.ignores:
            return
        if signal is None:
            # dockerd's own kill: it ends the VM, whatever is unwritten.
            self.ends_at = self.clock.now
            return
        self.end_soon()

    def end_soon(self):
        if self.paused:
            return
        if self.ends_at is None:
            self.ends_at = self.clock.now + self.ends_after


class FakeClock(object):

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class EndTestBase(base.TestCase):

    def setUp(self):
        super(EndTestBase, self).setUp()
        self.clock = FakeClock()
        self.tasks = mock.Mock()
        p = mock.patch.object(held_stop, '_task_stub',
                              return_value=self.tasks)
        p.start()
        self.addCleanup(p.stop)

    def _docker(self, **kwargs):
        docker = FakeDocker(self.clock, **kwargs)
        self.tasks.Kill.side_effect = lambda *a, **k: docker.end_soon()
        return docker

    def _end(self, docker, **kwargs):
        held_stop.end(docker, 'c-1', clock=self.clock, sleep=self.clock.sleep,
                      **kwargs)


class EndTest(EndTestBase):

    def test_a_process_that_ends_on_its_signal_is_never_killed(self):
        docker = self._docker(ignores=())

        self._end(docker, grace=30)

        self.assertEqual(['SIGTERM'], docker.kills)
        self.tasks.Kill.assert_not_called()

    def test_the_grace_ends_in_a_kill_through_containerd_not_dockerd(self):
        # The guest takes five minutes to write the volume back.
        docker = self._docker(ends_after=300)

        self._end(docker, grace=30)

        self.assertFalse(docker.running())
        # dockerd only ever signalled; its own kill was never asked for.
        self.assertEqual(['SIGTERM'], docker.kills)
        request = self.tasks.Kill.call_args.args[0]
        self.assertEqual(('c-1', held_stop.SIGKILL, True),
                         (request.container_id, request.signal, request.all))
        self.assertEqual(
            (('containerd-namespace', 'moby'),),
            self.tasks.Kill.call_args.kwargs['metadata'])
        # Waited for the whole write-back, not ten seconds of it.
        self.assertGreaterEqual(self.clock.now, 330)

    def test_an_outright_kill_is_marked_through_dockerd_and_made_past_it(self):
        docker = self._docker(ends_after=200)

        self._end(docker, signal='SIGKILL')

        # SIGCONT marks the container stopped by hand, so its restart
        # policy does not bring it back; it cannot end or stop a process.
        self.assertEqual(['SIGCONT'], docker.kills)
        self.tasks.Kill.assert_called_once()
        self.assertFalse(docker.running())
        self.assertLess(self.clock.now, 210)

    def test_the_container_s_own_stop_signal_is_used(self):
        docker = self._docker(ignores=(), stop_signal='SIGQUIT')
        self._end(docker)
        self.assertEqual(['SIGQUIT'], docker.kills)

    def test_a_signal_given_is_sent_as_is(self):
        docker = self._docker(ignores=())
        self._end(docker, signal='SIGINT', grace=5)
        self.assertEqual(['SIGINT'], docker.kills)

    def test_no_grace_given_is_docker_s_ten_seconds(self):
        docker = self._docker(ends_after=0)
        self._end(docker)
        self.assertGreaterEqual(self.clock.now, held_stop.DEFAULT_GRACE)
        self.assertLess(self.clock.now,
                        held_stop.DEFAULT_GRACE + 2 * held_stop.POLL_INTERVAL)

    def test_one_that_never_ends_is_killed_through_dockerd_at_last(self):
        self.config(passthrough_release_timeout=60, group='docker')
        docker = self._docker(ends_after=10 ** 6)

        self._end(docker, grace=5)

        self.assertEqual(['SIGTERM', None], docker.kills)
        self.assertFalse(docker.running())

    def test_containerd_out_of_reach_falls_back_to_dockerd_at_last(self):
        self.config(passthrough_release_timeout=60, group='docker')
        docker = self._docker(ends_after=300)
        self.tasks.Kill.side_effect = RuntimeError('no such socket')

        self._end(docker, grace=5)

        self.assertEqual(['SIGTERM', None], docker.kills)
        # Not at once: only once the release timeout ran out.
        self.assertGreaterEqual(self.clock.now, 65)

    def test_a_failed_kill_of_a_container_releasing_is_waited_out(self):
        # The process ended on its signal; the runtime, busy writing the
        # volume back, does not answer the kill, then reports the end.
        docker = self._docker(ignores=(), ends_after=250)
        self.tasks.Kill.side_effect = RuntimeError('Receive packet timeout')

        self._end(docker, grace=10)

        self.assertEqual(['SIGTERM'], docker.kills)
        self.assertFalse(docker.running())

    def test_a_container_already_ended_is_left_alone(self):
        docker = self._docker()
        docker.ends_at = 0.0

        self._end(docker)

        self.assertEqual([], docker.kills)
        self.tasks.Kill.assert_not_called()

    def test_a_container_that_ends_before_its_signal_is_no_error(self):
        docker = self._docker()

        def refused(container_id, signal=None):
            docker.ends_at = 0.0
            raise RuntimeError('Container c-1 is not running')
        docker.kill = refused

        self._end(docker)

        self.tasks.Kill.assert_not_called()


class EdgesTest(EndTestBase):
    """Found in review against moby daemon/kill.go."""

    def test_a_paused_container_is_thawed_before_anything_else(self):
        # An image with its own StopSignal: dockerd thaws for that one
        # only, so neither SIGCONT nor any other signal would, and a frozen
        # process outlives SIGKILL until the release timeout ran out.
        docker = self._docker(stop_signal='SIGQUIT', ends_after=100)
        docker.paused = True

        self._end(docker, signal='SIGKILL')

        self.assertEqual('unpause', docker.calls[0])
        self.assertFalse(docker.running())
        self.assertNotIn(None, docker.kills)
        self.assertLess(self.clock.now, 110)

    def test_ending_just_as_the_grace_runs_out_is_no_error(self):
        docker = self._docker()

        def gone_already(*args, **kwargs):
            docker.ends_at = self.clock.now
            raise RuntimeError('NotFound: no such task')
        self.tasks.Kill.side_effect = gone_already

        self._end(docker, grace=5)

        # Not followed by dockerd's kill, which would answer 409.
        self.assertEqual(['SIGTERM'], docker.kills)

    def test_dockerd_s_kill_refused_for_an_ended_container_is_no_error(self):
        self.config(passthrough_release_timeout=20, group='docker')
        docker = self._docker(ends_after=10 ** 6)

        def ends_on_dockerd_kill(container_id, signal=None):
            if signal is None:
                docker.ends_at = self.clock.now
                raise RuntimeError('Container c-1 is not running')
            docker.kills.append(signal)
        docker.kill = ends_on_dockerd_kill

        self._end(docker, grace=5)

        self.assertFalse(docker.running())

    def test_after_dockerd_s_kill_it_returns_only_once_ended(self):
        # reboot starts the container right after: it must have ended.
        self.config(passthrough_release_timeout=20, group='docker')
        docker = self._docker(ends_after=10 ** 6)
        original = docker.kill

        def slow_dockerd_kill(container_id, signal=None):
            if signal is None:
                docker.kills.append(None)
                docker.ends_at = self.clock.now + 12
                return
            original(container_id, signal)
        docker.kill = slow_dockerd_kill

        self._end(docker, grace=5)

        self.assertFalse(docker.running())


class RestartIsCancelledTest(EndTestBase):
    """dockerd keeps an `always` container from coming back only if its
    restart manager was cancelled, and it cancels it for the container's
    own stop signal alone (any signal when there is none). Measured: a
    container with --stop-signal SIGQUIT, marked with SIGCONT, was
    restarted by dockerd the moment its VM let go of the volume.
    """

    def test_an_outright_kill_cancels_with_the_container_s_own_signal(self):
        docker = self._docker(stop_signal='SIGQUIT', ends_after=100)

        self._end(docker, signal='SIGKILL')

        self.assertEqual(['SIGQUIT'], docker.kills)
        self.assertTrue(docker.cancelled)
        self.tasks.Kill.assert_called_once()

    def test_without_one_sigcont_cancels(self):
        docker = self._docker(ends_after=100)
        self._end(docker, signal='SIGKILL')
        self.assertEqual(['SIGCONT'], docker.kills)
        self.assertTrue(docker.cancelled)

    def test_another_signal_is_followed_by_the_own_one_before_the_kill(self):
        docker = self._docker(stop_signal='SIGQUIT', ignores=('SIGINT',),
                              ends_after=100)

        self._end(docker, signal='SIGINT', grace=5)

        self.assertEqual(['SIGINT', 'SIGQUIT'], docker.kills)
        self.assertTrue(docker.cancelled)

    def test_a_cancel_signal_not_answered_is_no_stop(self):
        # The process ended on the first signal; a runtime still writing
        # the volume back did not answer the second (Kata 492d199, 1 vCPU:
        # dockerd 500, "Receive packet timeout").
        docker = self._docker(stop_signal='SIGQUIT', ignores=(),
                              ends_after=250)
        original = docker.kill

        def busy(container_id, signal=None):
            if signal == 'SIGQUIT':
                raise RuntimeError('500: kill process: ttrpc err: Receive '
                                   'packet timeout')
            original(container_id, signal)
        docker.kill = busy

        self._end(docker, signal='SIGINT', grace=10)

        self.tasks.Kill.assert_called_once()
        self.assertFalse(docker.running())
        self.assertNotIn(None, docker.kills)

    def test_the_own_signal_named_another_way_is_the_same_signal(self):
        docker = self._docker(stop_signal='3', ignores=('QUIT',),
                              ends_after=100)
        self._end(docker, signal='QUIT', grace=5)
        # dockerd parses both to 3; no second signal.
        self.assertEqual(['QUIT'], docker.kills)


class IsKillTest(base.TestCase):

    def test_names_of_kill(self):
        for signal in (None, 'None', '9', 'KILL', 'SIGKILL', 'sigkill'):
            self.assertTrue(held_stop.is_kill(signal), signal)
        for signal in ('SIGTERM', '15', 'SIGUSR1', 'CONT'):
            self.assertFalse(held_stop.is_kill(signal), signal)


class DriverEndsHeldContainersThisWayTest(base.TestCase):
    """Every way the driver ends a container goes through held_stop.end
    when the container holds a passed-through volume, and none of them
    asks dockerd to kill it.
    """

    def setUp(self):
        super(DriverEndsHeldContainersThisWayTest, self).setUp()
        from zun.container.docker import driver
        from zun.container.docker import utils as docker_utils
        self.driver_mod = driver
        self.driver = driver.DockerDriver.__new__(driver.DockerDriver)
        self.docker = mock.MagicMock()
        p = mock.patch.object(docker_utils, 'docker_client')
        client = p.start()
        self.addCleanup(p.stop)
        client.return_value.__enter__.return_value = self.docker
        self.end = self._patch(held_stop, 'end')
        self.holds = self._patch(driver.DockerDriver, '_holds_passthrough',
                                 return_value=True)
        for name in ('_record_exit_code', '_prepare_passthrough_volumes',
                     '_cleanup_network_for_container', '_remove_resolv_conf',
                     '_release_networks_left_unused'):
            self._patch(driver.DockerDriver, name)
        self._patch(driver.zun_network, 'driver')
        self.container = mock.Mock(container_id='c-1', addresses={})
        self.context = mock.Mock()

    def _patch(self, target, name, **kwargs):
        p = mock.patch.object(target, name, **kwargs)
        started = p.start()
        self.addCleanup(p.stop)
        return started

    def _never_dockerd_kill(self):
        self.docker.stop.assert_not_called()
        self.docker.restart.assert_not_called()
        self.docker._post.assert_not_called()
        for call in self.docker.kill.call_args_list:
            self.fail('dockerd was asked to kill: %s' % (call,))
        for call in self.docker.remove_container.call_args_list:
            self.assertFalse(call.kwargs.get('force'), call)

    def test_stop(self):
        self.driver.stop(self.context, self.container, 30)
        self.end.assert_called_once_with(self.docker, 'c-1', grace=30,
                                         signal=None)
        self._never_dockerd_kill()

    def test_stop_with_a_signal(self):
        self.driver.stop(self.context, self.container, 30, signal='SIGINT')
        self.end.assert_called_once_with(self.docker, 'c-1', grace=30,
                                         signal='SIGINT')
        self._never_dockerd_kill()

    def test_reboot(self):
        self.driver.reboot(self.context, self.container, 20)
        self.end.assert_called_once_with(self.docker, 'c-1', grace=20,
                                         signal=None)
        self.docker.start.assert_called_once_with('c-1')
        self._never_dockerd_kill()

    def test_kill(self):
        for signal in (None, 'SIGKILL', '9'):
            self.end.reset_mock()
            self.driver.kill(self.context, self.container, signal)
            self.end.assert_called_once_with(self.docker, 'c-1',
                                             signal='SIGKILL')
        self._never_dockerd_kill()

    def test_kill_with_another_signal_only_signals(self):
        self.driver.kill(self.context, self.container, 'SIGUSR1')
        self.end.assert_not_called()
        self.docker.kill.assert_called_once_with('c-1', 'SIGUSR1')

    def test_forced_delete_and_so_rebuild(self):
        self.driver.delete(self.context, self.container, True)
        self.end.assert_called_once_with(self.docker, 'c-1',
                                         signal='SIGKILL')
        self.docker.remove_container.assert_called_once_with('c-1',
                                                             force=False)
        self._never_dockerd_kill()

    def test_a_container_without_a_passed_volume_is_ended_as_before(self):
        self.holds.return_value = False
        self.driver.stop(self.context, self.container, 30)
        self.driver.delete(self.context, self.container, True)
        self.end.assert_not_called()
        self.docker.stop.assert_called_once_with('c-1', timeout=30)
        self.docker.remove_container.assert_called_once_with('c-1',
                                                             force=True)


class HoldsPassthroughTest(base.TestCase):

    def setUp(self):
        super(HoldsPassthroughTest, self).setUp()
        from zun.container.docker import driver
        from zun import objects
        self.objects = objects
        self.driver = driver.DockerDriver.__new__(driver.DockerDriver)
        self.config(block_passthrough_runtimes=['kata-qemu'], group='volume')
        self.runtime = mock.patch.object(driver.DockerDriver, '_runtime_of',
                                         return_value='kata-qemu').start()
        self.uses = mock.patch.object(driver.DockerDriver,
                                      'uses_block_passthrough').start()
        self.volmaps = mock.patch.object(objects.VolumeMapping,
                                         'list_by_container').start()
        self.addCleanup(mock.patch.stopall)
        self.volmaps.return_value = [mock.Mock(), mock.Mock()]

    def _holds(self, cls=None):
        container = (cls or self.objects.Container)(self.context, uuid='c-1')
        return self.driver._holds_passthrough(self.context, container)

    def test_one_passed_volume_is_enough(self):
        self.uses.side_effect = [False, True]
        self.assertTrue(self._holds())

    def test_volumes_on_the_node_mount_do_not_count(self):
        self.uses.return_value = False
        self.assertFalse(self._holds())

    def test_a_runtime_not_listed_does_not_look(self):
        self.runtime.return_value = 'runc'
        self.assertFalse(self._holds())
        self.volmaps.assert_not_called()

    def test_capsule_members_are_not_this_driver_s_to_hold(self):
        self.assertFalse(self._holds(self.objects.CapsuleContainer))
