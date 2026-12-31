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

"""Who starts a host's containers again when the host is back.

dockerd does, by their restart policies, the moment it is up: before
this service has looked at the records, so also those that were moved to
another host while this one was dark. Started with --restart=false it
starts none, and this service starts them, after it has removed what the
records no longer put here.
"""

from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.compute import manager
import zun.conf
from zun.container.docker import driver as docker_driver
from zun.tests import base

CONF = zun.conf.CONF


def _container(policy, status, task_state=None):
    return mock.Mock(
        uuid='u', status=status, task_state=task_state,
        restart_policy=(
            {'Name': policy, 'MaximumRetryCount': '0'} if policy else None))


class TestWhatTheDaemonWouldHaveStarted(base.TestCase):

    # policy, recorded, found, started
    CASES = (
        ('always', consts.RUNNING, consts.STOPPED, True),
        ('unless-stopped', consts.RUNNING, consts.STOPPED, True),
        # The host went dark under it: that is a failure, not its own end.
        ('on-failure', consts.RUNNING, consts.STOPPED, True),
        # dockerd starts these whatever they were.
        ('always', consts.STOPPED, consts.STOPPED, True),
        # Stopped by their owner, and stay so.
        ('unless-stopped', consts.STOPPED, consts.STOPPED, False),
        ('on-failure', consts.STOPPED, consts.STOPPED, False),
        # dockerd would not have, and nothing here says the owner would.
        (None, consts.RUNNING, consts.STOPPED, False),
        ('no', consts.RUNNING, consts.STOPPED, False),
        # Up already: the daemon was not told to leave them.
        ('always', consts.RUNNING, consts.RUNNING, False),
        # Never made, or not known to the runtime.
        ('always', consts.CREATED, consts.CREATED, False),
        ('always', consts.ERROR, consts.ERROR, False),
        ('always', consts.RUNNING, consts.ERROR, False),
    )

    def test_by_its_policy_and_what_it_was(self):
        for policy, recorded, found, started in self.CASES:
            with self.subTest(policy=policy, recorded=recorded, found=found):
                self.assertEqual(
                    started,
                    manager.Manager._daemon_would_have_started(
                        _container(policy, recorded), recorded, found))

    def test_not_one_on_its_way_out(self):
        self.assertFalse(manager.Manager._daemon_would_have_started(
            _container('always', consts.RUNNING, consts.CONTAINER_DELETING),
            consts.RUNNING, consts.STOPPED))


class TestTheServiceStartsThem(base.TestCase):

    def _manager(self, found):
        with mock.patch.object(manager.Manager, '__init__',
                               return_value=None):
            m = manager.Manager()
        m.host = 'node-1'
        m.driver = mock.Mock(spec=docker_driver.DockerDriver)
        m.driver.list.return_value = (
            [mock.Mock(uuid='u', status=found)], [])
        m._backfill_mac_addresses = mock.Mock()
        m._resume_capsules = mock.Mock()
        m._remount_volume = mock.Mock()
        m._init_container = mock.Mock(return_value=False)
        m.container_start = mock.Mock()
        m._start_what_the_daemon_left = mock.Mock()
        return m

    def _start(self, m, container):
        with mock.patch('zun.objects.Container.list_by_host',
                        return_value=[container]):
            m._init_containers(mock.sentinel.context)

    def test_asked_to_it_starts_what_the_daemon_left(self):
        CONF.set_override('start_containers_the_daemon_left', True,
                          group='compute')
        m = self._manager(consts.STOPPED)
        container = _container('always', consts.RUNNING)

        self._start(m, container)

        m._start_what_the_daemon_left.assert_called_once_with(
            mock.sentinel.context, [container])
        # Not by the call an owner's start makes: that one tries once.
        m.container_start.assert_not_called()

    def test_not_asked_to_it_leaves_them_to_the_daemon(self):
        m = self._manager(consts.STOPPED)

        self._start(m, _container('always', consts.RUNNING))

        m._start_what_the_daemon_left.assert_called_once_with(
            mock.sentinel.context, [])

    def test_an_operation_taken_up_again_decides_for_itself(self):
        CONF.set_override('start_containers_the_daemon_left', True,
                          group='compute')
        m = self._manager(consts.STOPPED)
        m._init_container.return_value = True

        self._start(m, _container('always', consts.RUNNING))

        m._start_what_the_daemon_left.assert_called_once_with(
            mock.sentinel.context, [])

    def test_what_it_was_is_read_before_anything_changes_it(self):
        CONF.set_override('start_containers_the_daemon_left', True,
                          group='compute')
        m = self._manager(consts.STOPPED)
        container = _container('unless-stopped', consts.RUNNING)

        def reconciled(context, c):
            c.status = consts.STOPPED
            return False
        m._init_container.side_effect = reconciled

        self._start(m, container)

        m._start_what_the_daemon_left.assert_called_once_with(
            mock.sentinel.context, [container])


class TestOneThatDoesNotStartIsTriedAgain(base.TestCase):
    """A host that is back is not all back at once.

    This service was up a minute and a half before the host's network
    agent was: the port of the first container could not be bound, the
    start failed, and nothing tried again. The container of a tenant who
    had asked for `always` stayed stopped until somebody started it by
    hand.
    """

    def setUp(self):
        super(TestOneThatDoesNotStartIsTriedAgain, self).setUp()
        with mock.patch.object(manager.Manager, '__init__',
                               return_value=None):
            self.m = manager.Manager()
        self.m.host = 'node-1'
        self.m._caught_up = mock.Mock(return_value=True)
        self.m._do_container_start = mock.Mock()
        self.context = mock.Mock()
        self.context.elevated.side_effect = lambda: mock.Mock()
        for name in ('action_start', 'action_finish'):
            patcher = mock.patch(
                'zun.objects.ContainerAction.%s' % name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        patcher = mock.patch('zun.common.utils.spawn_n',
                             side_effect=lambda f, *a, **k: f(*a, **k))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch('time.sleep')
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def _one(self, **kw):
        fields = dict(uuid='u', host='node-1', status=consts.STOPPED,
                      task_state=None, project_id='p')
        fields.update(kw)
        return mock.Mock(**fields)

    def test_until_it_starts(self):
        self.m._do_container_start.side_effect = [
            RuntimeError('vif_type(binding_failed) is not supported'),
            RuntimeError('vif_type(binding_failed) is not supported'),
            None]

        self.m._start_until_they_run(self.context, [self._one()])

        self.assertEqual(3, self.m._do_container_start.call_count)
        self.assertEqual(2, self.sleep.call_count)

    def test_one_the_records_still_have_running(self):
        # They do, until this service has written what it found: the
        # host went down under it, and nothing was there to record that.
        # Seen on a node: taken for one that runs, it was never started.
        self.m._start_until_they_run(
            self.context, [self._one(status=consts.RUNNING)])

        self.m._do_container_start.assert_called_once()

    def test_one_that_starts_is_not_started_twice(self):
        self.m._start_until_they_run(self.context, [self._one()])

        self.m._do_container_start.assert_called_once()
        self.sleep.assert_not_called()

    def test_only_those_that_did_not(self):
        good, bad = self._one(uuid='good'), self._one(uuid='bad')
        calls = []

        def start(context, container, **kw):
            calls.append(container.uuid)
            if container.uuid == 'bad' and calls.count('bad') == 1:
                raise RuntimeError('not yet')
        self.m._do_container_start.side_effect = start

        self.m._start_until_they_run(self.context, [good, bad])

        self.assertEqual(['bad', 'bad', 'good'], sorted(calls))

    def test_not_for_ever(self):
        CONF.set_override('start_containers_the_daemon_left_within', 60,
                          group='compute')
        self.m._do_container_start.side_effect = RuntimeError('never')
        now = [1000.0]
        self.sleep.side_effect = lambda seconds: now.__setitem__(
            0, now[0] + seconds)

        with mock.patch('time.monotonic', side_effect=lambda: now[0]):
            self.m._start_until_they_run(self.context, [self._one()])

        self.assertLessEqual(now[0] - 1000.0, 60)
        self.assertGreater(self.m._do_container_start.call_count, 2)

    def test_not_one_that_went_away_meanwhile(self):
        self.m._do_container_start.side_effect = RuntimeError('not yet')
        self.m._caught_up.side_effect = [True, False]

        self.m._start_until_they_run(self.context, [self._one()])

        self.m._do_container_start.assert_called_once()

    def test_not_one_its_owner_has_taken_in_hand(self):
        for change in ({'status': consts.RUNNING},
                       {'task_state': consts.CONTAINER_DELETING},
                       {'status': consts.DELETING},
                       {'host': 'node-2'}):
            with self.subTest(change=change):
                self.m._do_container_start.reset_mock()
                self.m._do_container_start.side_effect = RuntimeError('no')
                container = self._one()

                def caught_up(c, change=change):
                    if self.m._do_container_start.called:
                        for name, value in change.items():
                            setattr(c, name, value)
                    return True
                self.m._caught_up.side_effect = caught_up

                self.m._start_until_they_run(self.context, [container])

                self.m._do_container_start.assert_called_once()

    def test_one_it_failed_itself_is_still_its_own(self):
        # A start that fails leaves the container in Error.
        container = self._one()

        def start(context, c, **kw):
            if self.m._do_container_start.call_count == 1:
                c.status = consts.ERROR
                raise RuntimeError('not yet')
        self.m._do_container_start.side_effect = start

        self.m._start_until_they_run(self.context, [container])

        self.assertEqual(2, self.m._do_container_start.call_count)

    def test_each_try_is_an_action_of_its_own_in_the_owners_project(self):
        self.m._do_container_start.side_effect = [RuntimeError('no'), None]
        stamp_1, stamp_2 = mock.sentinel.first, mock.sentinel.second

        with mock.patch('oslo_utils.timeutils.utcnow',
                        side_effect=[stamp_1, stamp_2]):
            self.m._start_until_they_run(self.context, [self._one()])

        self.assertEqual(2, self.action_start.call_count)
        contexts = [c.args[0] for c in self.action_start.call_args_list]
        self.assertEqual(['p', 'p'], [c.project_id for c in contexts])
        self.assertEqual(
            2, len(set(c.request_id for c in contexts)),
            'an action is found again by its request id')
        # Seen on a node: three tries, all begun at the same second.
        self.assertEqual(
            [stamp_1, stamp_2], [c.timestamp for c in contexts])
        # And finished under the same one it was recorded with.
        self.assertEqual(
            contexts, [c.args[0] for c in self.action_finish.call_args_list])
        self.assertEqual(
            contexts,
            [c.args[0] for c in self.m._do_container_start.call_args_list])


class TestATryThatIsTriedAgainIsNoError(base.TestCase):
    """What is expected while a host comes back is not logged as an error.

    Each try that failed left an ERROR beside the warning that says it
    is tried again, and whoever counts errors was told of a failure three
    times for a container that started by itself a minute later.
    """

    def setUp(self):
        super(TestATryThatIsTriedAgainIsNoError, self).setUp()
        with mock.patch.object(manager.Manager, '__init__',
                               return_value=None):
            self.m = manager.Manager()
        self.m.host = 'node-1'
        self.m.driver = mock.Mock()
        self.m._attach_volumes_at_start = mock.Mock()
        self.m._fail_container = mock.Mock()
        self.m._update_task_state = mock.MagicMock()
        patcher = mock.patch('zun.compute.notifications.lifecycle')
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(manager, 'LOG')
        self.log = patcher.start()
        self.addCleanup(patcher.stop)
        for name in ('event_start', 'event_finish'):
            patcher = mock.patch(
                'zun.objects.ContainerActionEvent.%s' % name)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _fails(self, error, **kw):
        self.m.driver.start.side_effect = error
        self.assertRaises(type(error), self.m._do_container_start,
                          mock.Mock(), mock.Mock(uuid='u'), **kw)

    def test_one_asked_for_is_an_error_as_before(self):
        self._fails(exception.DockerError('binding_failed'))
        self.log.error.assert_called_once()

        self.log.reset_mock()
        self._fails(RuntimeError('no'))
        self.log.exception.assert_called_once()

    def test_one_that_is_tried_again_is_not(self):
        for error in (exception.DockerError('binding_failed'),
                      RuntimeError('no')):
            self._fails(error, to_be_tried_again=True)

        self.log.error.assert_not_called()
        self.log.exception.assert_not_called()
        # It is written down as failed all the same: the next try reads it.
        self.assertEqual(2, self.m._fail_container.call_count)

    def test_the_tries_of_a_host_that_is_back_say_so(self):
        self.m._caught_up = mock.Mock(return_value=True)
        self.m._do_container_start = mock.Mock()
        container = mock.Mock(uuid='u', host='node-1', task_state=None,
                              status=consts.RUNNING, project_id='p')
        with mock.patch('zun.objects.ContainerAction.action_start'), \
                mock.patch('zun.objects.ContainerAction.action_finish'):
            self.m._started_or_not_ours_to_start(mock.Mock(), container,
                                                 False)

        self.m._do_container_start.assert_called_once_with(
            mock.ANY, container, to_be_tried_again=True)
