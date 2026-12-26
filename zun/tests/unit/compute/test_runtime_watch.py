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

"""A container that does something by itself is heard of as it happens.

Measured before this: `sleep 8; exit 3` with nobody reading the container
was reported ended 61 seconds after it ended, and of two restarts under
`on-failure:2` one was reported.
"""

import threading
import time
from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.compute import runtime_watch
from zun.container.docker import driver as docker_driver
from zun.tests import base

UUID = 'ea8e2a25-2901-438d-8157-de7ffd68d051'


def _said(action, name='zun-' + UUID, **attributes):
    return {'Type': 'container', 'Action': action,
            'Actor': {'ID': 'ddcb39a3fcec',
                      'Attributes': dict(attributes, name=name)},
            'time': 1796955216, 'timeNano': 1796955216249000000}


class TestWhatIsHeard(base.TestCase):

    def test_an_ending_carries_the_code_it_ended_with(self):
        heard = docker_driver.DockerDriver._heard(_said('die', exitCode='3'))

        self.assertAlmostEqual(1796955216.249, heard.pop('time'), places=3)
        self.assertEqual({'uuid': UUID, 'action': 'die', 'exit_code': 3},
                         heard)

    def test_a_health_verdict_is_heard_as_one(self):
        heard = docker_driver.DockerDriver._heard(
            _said('health_status: unhealthy'))

        self.assertEqual('health_status', heard['action'])

    def test_what_is_not_listened_for_is_passed_over(self):
        for action in ('exec_start: sh', 'exec_die', 'create', 'kill'):
            self.assertIsNone(
                docker_driver.DockerDriver._heard(_said(action)))

    def test_a_removal_is_listened_for(self):
        self.assertEqual('destroy', docker_driver.DockerDriver._heard(
            _said('destroy'))['action'])

    def test_a_container_nobody_here_made_is_passed_over(self):
        self.assertIsNone(docker_driver.DockerDriver._heard(
            _said('die', name='buildx_buildkit_default', exitCode='0')))

    def test_only_these_are_asked_of_the_runtime(self):
        driver = docker_driver.DockerDriver.__new__(
            docker_driver.DockerDriver)
        with mock.patch('zun.container.docker.utils.docker_client') as dc:
            docker = dc.return_value.__enter__.return_value
            docker.events.return_value = iter(
                [_said('die', exitCode='1'), _said('exec_die'), 'garbage'])

            heard = list(driver.runtime_events(1796955200.7))

        self.assertEqual(['die'], [h['action'] for h in heard])
        docker.events.assert_called_once_with(
            since=1796955200, decode=True,
            filters={'type': 'container',
                     'event': ['die', 'start', 'oom', 'health_status',
                               'destroy']})


class TestActingOnIt(base.TestCase):

    def setUp(self):
        super(TestActingOnIt, self).setUp()
        self.driver = mock.Mock()
        self.watch = runtime_watch.RuntimeWatch(self.driver, 'node1')
        self.container = mock.Mock(host='node1', task_state=None,
                                   status=consts.RUNNING, exit_code=0,
                                   auto_remove=False)
        self.container.obj_what_changed.return_value = set()
        patcher = mock.patch.object(runtime_watch.objects.Container,
                                    'get_by_uuid',
                                    return_value=self.container)
        self.get = patcher.start()
        self.addCleanup(patcher.stop)

    def _hear(self, action='die', **more):
        self.watch.heard(mock.sentinel.context,
                         dict({'uuid': UUID, 'action': action,
                               'time': 1.0, 'exit_code': None}, **more))

    def _the_runtime_says(self, **fields):
        def show(context, container):
            for name, value in fields.items():
                setattr(container, name, value)
            container.obj_what_changed.return_value = set(fields)
        self.driver.show.side_effect = show

    def test_one_that_ended_is_read_and_saved_at_once(self):
        self._the_runtime_says(status=consts.STOPPED, exit_code=3)

        self._hear(exit_code=3)

        self.driver.show.assert_called_once_with(mock.sentinel.context,
                                                 self.container)
        self.container.save.assert_called_once_with(
            mock.sentinel.context, if_unmoved=True)
        self.assertEqual(3, self.container.exit_code)

    def test_one_already_up_again_keeps_the_code_the_run_ended_with(self):
        # Its policy restarted it before it could be asked: docker's
        # answer for a running container says exit code 0.
        self._the_runtime_says(restart_count=1)

        self._hear(exit_code=1)

        self.assertEqual(1, self.container.exit_code)
        self.container.save.assert_called_once_with(
            mock.sentinel.context, if_unmoved=True)

    def test_one_that_stopped_for_good_has_the_runtimes_own_code(self):
        self._the_runtime_says(status=consts.STOPPED, exit_code=137)

        self._hear(exit_code=1)

        self.assertEqual(137, self.container.exit_code)

    def test_what_an_operation_did_is_left_to_the_operation(self):
        # A stop ends the process: that is the stop, which writes how
        # it ended, and not the container having exited.
        self.container.task_state = consts.CONTAINER_STOPPING

        self._hear(exit_code=137)

        self.driver.show.assert_not_called()
        self.container.save.assert_not_called()

    def test_heard_after_the_operation_wrote_it_changes_nothing(self):
        self.container.status = consts.STOPPED
        self.container.exit_code = 137

        self._hear(exit_code=137)

        self.container.save.assert_not_called()

    def test_one_already_marked_removed_still_gets_how_it_ended(self):
        # `docker run --rm sh -c 'exit 7'`: a show found it gone and
        # marked it deleted before the event was acted on.
        self.container.status = consts.DELETED
        self.container.auto_remove = True
        self.container.exit_code = None
        self.container.finished_at = None

        self._hear(exit_code=7, time=1796984158.4)

        self.driver.show.assert_not_called()
        self.assertEqual(7, self.container.exit_code)
        self.assertEqual('2026-12-11T10:15:58+00:00',
                         self.container.finished_at.isoformat())
        self.container.save.assert_called_once_with(mock.sentinel.context)

    def test_a_clean_exit_is_told_of_too(self):
        # 0 is what the record held while it ran: only when it ended
        # says that it has.
        self.container.status = consts.DELETED
        self.container.auto_remove = True
        self.container.exit_code = 0
        self.container.finished_at = None

        self._hear(exit_code=0, time=1796984158.4)

        self.assertIsNotNone(self.container.finished_at)
        self.container.save.assert_called_once_with(mock.sentinel.context)

    def _removed_is_told(self):
        self.removed = mock.Mock()
        self.watch = runtime_watch.RuntimeWatch(self.driver, 'node1',
                                                removed=self.removed)

    def test_one_found_removed_has_what_it_held_released(self):
        """`--rm`, with nobody asking after it: released when it ends.

        What a removed container held is released by whoever marks it
        removed. A show and the state sync did; this look marked it and
        released nothing, and the sync skips what is marked already --
        so a container nobody was waiting on (Portainer's auto remove)
        kept its ports until the periodic delete: its address was
        resolved for 25 to 53 s after it had gone (production,
        2026-12-26), where one whose client waited took 2 to 11.
        """
        self._removed_is_told()
        self.container.auto_remove = True

        def gone(context, container):
            container.status = consts.DELETED
        self.driver.show.side_effect = gone

        self._hear(exit_code=0, time=1796984158.4)

        self.removed.assert_called_once_with(mock.sentinel.context,
                                             self.container)

    def test_one_already_marked_removed_has_it_released_too(self):
        self._removed_is_told()
        self.container.status = consts.DELETED
        self.container.auto_remove = True
        self.container.exit_code = None
        self.container.finished_at = None

        self._hear(exit_code=7, time=1796984158.4)

        self.removed.assert_called_once_with(mock.sentinel.context,
                                             self.container)

    def test_one_still_there_when_it_died_is_seen_to_when_it_is_removed(
            self):
        # The runtime removes it a moment after it ends: asked at the
        # ending it may still be there, and is found Stopped.
        self._removed_is_told()
        self.container.auto_remove = True
        self.container.status = consts.STOPPED

        def gone(context, container):
            container.status = consts.DELETED
        self.driver.show.side_effect = gone

        self._hear(action='destroy')

        self.removed.assert_called_once_with(mock.sentinel.context,
                                             self.container)

    def test_the_removal_of_any_other_container_is_not_looked_into(self):
        # Removed by an operation, which sees to it; or behind our back,
        # which the state sync heals.
        self._removed_is_told()
        self.container.auto_remove = False
        self.container.status = consts.STOPPED

        self._hear(action='destroy')

        self.driver.show.assert_not_called()
        self.removed.assert_not_called()

    def test_a_release_that_fails_does_not_stop_the_look(self):
        self._removed_is_told()
        self.removed.side_effect = Exception('no')
        self.container.status = consts.DELETED
        self.container.auto_remove = True
        self.container.exit_code = None
        self.container.finished_at = None

        self._hear(exit_code=7, time=1796984158.4)

        self.assertEqual(7, self.container.exit_code)

    def test_what_the_event_said_is_in_the_write_that_marks_it_gone(self):
        self.container.auto_remove = True
        self.container.exit_code = 0
        self.container.finished_at = None
        seen = {}

        def gone(context, container):
            # The driver saves there and then; what is held goes with it.
            seen.update(code=container.exit_code,
                        when=container.finished_at)
            container.status = consts.DELETED
        self.driver.show.side_effect = gone

        self._hear(exit_code=7, time=1796984158.4)

        self.assertEqual(7, seen['code'])
        self.assertIsNotNone(seen['when'])
        self.container.save.assert_not_called()

    def test_one_removed_whose_ending_is_known_is_left(self):
        self.container.status = consts.DELETED
        self.container.auto_remove = True
        self.container.exit_code = 7
        self.container.finished_at = mock.sentinel.when

        self._hear(exit_code=7)
        self._hear(action='destroy')

        self.container.save.assert_not_called()

    def test_one_somebody_deleted_is_theirs_to_write(self):
        self.container.status = consts.DELETED
        self.container.auto_remove = False
        self.container.exit_code = None

        self._hear(exit_code=137)

        self.container.save.assert_not_called()

    def test_a_container_of_another_node_is_not_this_ones_to_write(self):
        self.container.host = 'node2'

        self._hear()

        self.driver.show.assert_not_called()

    def test_one_with_no_record_is_passed_over(self):
        self.get.side_effect = exception.ContainerNotFound(container=UUID)

        self._hear()

        self.driver.show.assert_not_called()

    def test_one_being_deleted_is_left_alone(self):
        self.container.status = consts.DELETING

        self._hear()

        self.driver.show.assert_not_called()


class TestALookThatIsBehind(TestActingOnIt):
    """A look is written only over the record it started from.

    Asking the runtime took long enough for somebody else to write a
    later look, and the earlier one written after it put the record
    back: Running over a container that had stopped (production,
    2026-12-11).
    """

    def test_the_container_is_read_and_asked_about_again(self):
        self._the_runtime_says(status=consts.STOPPED, exit_code=3)
        self.container.save.side_effect = [False, True]

        self._hear(exit_code=3)

        self.assertEqual(2, self.get.call_count)
        self.assertEqual(2, self.driver.show.call_count)
        self.assertEqual(2, self.container.save.call_count)

    def test_and_then_left_to_the_sync(self):
        self._the_runtime_says(status=consts.STOPPED, exit_code=3)
        self.container.save.return_value = False

        self._hear(exit_code=3)

        self.assertEqual(runtime_watch.LOOKS, self.container.save.call_count)


class TestNoMoreThanSoManyAtOnce(base.TestCase):

    def test_the_rest_wait_their_turn_and_are_all_attended_to(self):
        watch = runtime_watch.RuntimeWatch(mock.Mock(), 'node1')
        watch._since = 1.0
        many = runtime_watch.LINES * 3
        watch.driver.runtime_events.return_value = iter(
            [{'uuid': 'c%d' % n, 'action': 'die', 'time': 2.0}
             for n in range(many)])
        acted, most, lock = [], [0], threading.Lock()

        def heard(context, event):
            with lock:
                most[0] = max(most[0], watch._attending)
            time.sleep(0.01)
            acted.append(event['uuid'])

        with mock.patch.object(watch, 'heard', side_effect=heard):
            watch._listen()
            _until_idle(watch)

        self.assertEqual(sorted('c%d' % n for n in range(many)),
                         sorted(acted))
        self.assertLessEqual(most[0], runtime_watch.LINES)
        self.assertEqual(0, watch._attending)
        self.assertEqual([], watch._unattended)


def _until_idle(watch, seconds=5):
    ends = time.time() + seconds
    while watch._waiting and time.time() < ends:
        time.sleep(0.01)
    assert not watch._waiting, 'still acting on %s' % watch._waiting


class TestEachContainerHasItsOwnLine(base.TestCase):
    """One container being restarted does not hold up the rest.

    Asking the runtime about a container it is restarting waits for the
    restart, twenty seconds and more on a busy node. With one line for
    all, four of six containers restarted twice were told of once
    (production, 2026-12-11).
    """

    def setUp(self):
        super(TestEachContainerHasItsOwnLine, self).setUp()
        self.watch = runtime_watch.RuntimeWatch(mock.Mock(), 'node1')
        self.watch._since = 1.0
        self.held = threading.Event()
        self.addCleanup(self.held.set)
        self.acted = []

    def _heard(self, context, event):
        if event['uuid'] == 'slow' and event['action'] == 'die':
            self.held.wait(5)
        self.acted.append((event['uuid'], event['action']))

    def _listen(self, *events):
        self.watch.driver.runtime_events.return_value = iter(
            [dict(e, time=2.0) for e in events])
        with mock.patch.object(self.watch, 'heard',
                               side_effect=self._heard):
            self.watch._listen()
            ends = time.time() + 5
            while ('quick', 'die') not in self.acted and time.time() < ends:
                time.sleep(0.01)
            before = list(self.acted)
            self.held.set()
            _until_idle(self.watch)
        return before

    def test_another_containers_event_does_not_wait(self):
        before = self._listen({'uuid': 'slow', 'action': 'die'},
                              {'uuid': 'quick', 'action': 'die'})

        # Acted on while the first was still being asked about.
        self.assertEqual([('quick', 'die')], before)

    def test_one_containers_events_keep_their_order(self):
        self._listen({'uuid': 'slow', 'action': 'die'},
                     {'uuid': 'slow', 'action': 'start'},
                     {'uuid': 'quick', 'action': 'die'},
                     {'uuid': 'slow', 'action': 'health_status'})

        self.assertEqual(
            [('slow', 'die'), ('slow', 'start'), ('slow', 'health_status')],
            [a for a in self.acted if a[0] == 'slow'])


class TestListening(base.TestCase):

    def test_one_that_cannot_be_acted_on_does_not_end_the_listening(self):
        driver = mock.Mock()
        driver.runtime_events.return_value = iter([
            {'uuid': 'a', 'action': 'die', 'time': 5.0, 'exit_code': 1},
            {'uuid': 'b', 'action': 'die', 'time': 7.0, 'exit_code': 2}])
        watch = runtime_watch.RuntimeWatch(driver, 'node1')
        watch._since = 1.0
        acted = []

        def heard(context, event):
            acted.append(event['uuid'])
            if event['uuid'] == 'a':
                raise RuntimeError('the database is away')

        with mock.patch.object(watch, 'heard', side_effect=heard):
            watch._listen()
            _until_idle(watch)

        self.assertEqual(['a', 'b'], sorted(acted))
        # Asked again from the last thing heard, not from the beginning.
        self.assertEqual(7.0, watch._since)

    def test_a_stream_that_ends_is_asked_for_again(self):
        driver = mock.Mock()
        watch = runtime_watch.RuntimeWatch(driver, 'node1')
        calls = []

        def listen():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('dockerd went away')
            watch.stop()

        with mock.patch.object(watch, '_listen', side_effect=listen), \
                mock.patch.object(runtime_watch, 'RETRY_SECONDS', 0.01):
            watch._run()

        self.assertEqual(2, len(calls))

    def test_a_driver_that_says_nothing_is_not_listened_to(self):
        watch = runtime_watch.RuntimeWatch(object(), 'node1')

        watch.start()

        self.assertIsNone(watch._thread)
