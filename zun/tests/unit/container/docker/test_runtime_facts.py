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

"""What docker knows of a container's restarts and endings is read.

It was not: the restart count stayed with docker, a round of a restart
read as exit code 0 because docker calls a container being restarted
`Running`, and when a process ended could only be had as "n seconds ago".
"""

import datetime
from unittest import mock

from zun.common import consts
from zun import conf
from zun.container.docker import driver as docker_driver
from zun.tests.unit.container import base
from zun.tests.unit.objects import utils as obj_utils


def _populate(response, **record):
    driver = docker_driver.DockerDriver.__new__(docker_driver.DockerDriver)
    container = mock.Mock(task_state=None, status=consts.RUNNING,
                          restart_count=None, oom_killed=None,
                          finished_at=None, started_at=None, exit_code=None)
    for name, value in record.items():
        setattr(container, name, value)
    driver._populate_container_state(container, response['State'], False)
    driver._populate_what_the_runtime_did(container, response, False)
    return container


EXITED = {'Status': 'exited', 'Running': False, 'ExitCode': 3,
          'StartedAt': '2026-12-11T01:39:28.337123456Z',
          'FinishedAt': '2026-12-11T01:39:36.123456789Z'}


class TestWhatTheRuntimeDid(base.DriverTestCase):

    def test_when_it_ended_is_kept_to_the_microsecond(self):
        container = _populate({'State': EXITED, 'RestartCount': 0,
                               'HostConfig': {'Runtime': 'kata'}})

        self.assertEqual(
            datetime.datetime(2026, 12, 11, 1, 39, 36, 123456),
            container.finished_at)
        self.assertEqual(0, container.restart_count)

    def test_one_that_never_ended_has_no_such_time(self):
        container = _populate({'State': {
            'Status': 'running', 'Running': True,
            'StartedAt': '2026-12-11T01:39:28Z',
            'FinishedAt': '0001-01-01T00:00:00Z'}, 'RestartCount': 0})

        self.assertIsNone(container.finished_at)
        self.assertIsNone(container.oom_killed)

    def test_when_the_run_before_ended_is_read_of_one_that_runs(self):
        # docker keeps it through the run after. Read only of one found
        # between runs, a container nobody looked at just then showed no
        # end, or the end of a run some rounds back, and one restarted
        # by its owner the end of whatever came before (production,
        # 2027-01-01).
        container = _populate({'State': {
            'Status': 'running', 'Running': True,
            'StartedAt': '2026-12-11T01:40:24.093Z',
            'FinishedAt': '2026-12-11T01:40:12.5Z'}, 'RestartCount': 0},
            finished_at=datetime.datetime(2026, 12, 11, 1, 39, 36))

        self.assertEqual(
            datetime.datetime(2026, 12, 11, 1, 40, 12, 500000),
            container.finished_at)
        self.assertIsNone(container.oom_killed)

    def test_an_end_the_record_has_is_not_written_again(self):
        # As the record gives it back: whole seconds, with a zone.
        held = datetime.datetime(2026, 12, 11, 1, 40, 12,
                                 tzinfo=datetime.timezone.utc)
        container = _populate({'State': {
            'Status': 'running', 'Running': True,
            'StartedAt': '2026-12-11T01:40:24.093Z',
            'FinishedAt': '2026-12-11T01:40:12.5Z'}, 'RestartCount': 0},
            finished_at=held)

        self.assertIs(held, container.finished_at)

    def test_dockers_yes_to_out_of_memory_is_believed(self):
        container = _populate({
            'State': dict(EXITED, ExitCode=137, OOMKilled=True),
            'HostConfig': {'Runtime': 'kata'}})

        self.assertIs(True, container.oom_killed)

    def test_its_no_is_a_no_where_it_can_see(self):
        container = _populate({
            'State': dict(EXITED, ExitCode=137, OOMKilled=False),
            'HostConfig': {'Runtime': 'runc'}})

        self.assertIs(False, container.oom_killed)

    def test_its_no_is_not_known_for_a_container_in_its_own_machine(self):
        # Measured 2026-12-11: `tail /dev/zero` under -m 128m in a kata
        # container ends 137 with OOMKilled false.
        container = _populate({
            'State': dict(EXITED, ExitCode=137, OOMKilled=False),
            'HostConfig': {'Runtime': 'kata'}}, oom_killed=None)

        self.assertIsNone(container.oom_killed)

    def test_a_round_of_a_restart_has_the_code_it_ended_with(self):
        # docker: Running true, Restarting true, ExitCode the round's.
        container = _populate({'State': {
            'Status': 'restarting', 'Running': True, 'Restarting': True,
            'ExitCode': 1, 'StartedAt': '2026-12-11T01:40:07Z',
            'FinishedAt': '2026-12-11T01:40:12.5Z'}, 'RestartCount': 0},
            exit_code=0)

        self.assertEqual(consts.RESTARTING, container.status)
        self.assertEqual(1, container.exit_code)
        self.assertEqual(
            datetime.datetime(2026, 12, 11, 1, 40, 12, 500000),
            container.finished_at)

    def test_the_next_run_is_read_at_the_look_after_the_count(self):
        # The look that found the count gone up was between runs. This
        # one finds the run, with nothing counted since.
        container = _populate({'State': {
            'Status': 'running', 'Running': True, 'ExitCode': 0,
            'StartedAt': '2026-12-11T01:40:24.093Z',
            'FinishedAt': '2026-12-11T01:40:12.5Z'}, 'RestartCount': 1},
            restart_count=1, exit_code=1,
            started_at=datetime.datetime(2026, 12, 11, 1, 40, 7))

        self.assertEqual(
            datetime.datetime(2026, 12, 11, 1, 40, 24, 93000),
            container.started_at)

    def test_between_runs_the_old_runs_start_is_left(self):
        container = _populate({'State': {
            'Status': 'restarting', 'Running': True, 'Restarting': True,
            'ExitCode': 1, 'StartedAt': '2026-12-11T01:40:08Z',
            'FinishedAt': '2026-12-11T01:40:12.5Z'}, 'RestartCount': 1},
            restart_count=0, exit_code=None,
            started_at=datetime.datetime(2026, 12, 11, 1, 40, 7))

        self.assertEqual(datetime.datetime(2026, 12, 11, 1, 40, 7),
                         container.started_at)

    def test_up_again_with_nothing_counted_runs_from_when_docker_says(self):
        # A daemon that came back and started it: no restart is counted,
        # and the run it is on began after the ending on record.
        container = _populate({'State': {
            'Status': 'running', 'Running': True, 'ExitCode': 0,
            'StartedAt': '2026-12-11T01:40:24.093Z',
            'FinishedAt': '2026-12-11T01:40:12.5Z'}, 'RestartCount': 0},
            restart_count=0, exit_code=0,
            started_at=datetime.datetime(2026, 12, 11, 1, 40, 7),
            finished_at=datetime.datetime(
                2026, 12, 11, 1, 40, 12, tzinfo=datetime.timezone.utc))

        self.assertEqual(
            datetime.datetime(2026, 12, 11, 1, 40, 24, 93000),
            container.started_at)

    def test_started_again_runs_from_when_docker_says(self):
        container = _populate({'State': {
            'Status': 'running', 'Running': True, 'ExitCode': 0,
            'StartedAt': '2026-12-11T01:40:24.093Z',
            'FinishedAt': '2026-12-11T01:40:12.5Z'}, 'RestartCount': 1},
            restart_count=0, exit_code=1,
            started_at=datetime.datetime(2026, 12, 11, 1, 40, 7))

        self.assertEqual(1, container.restart_count)
        self.assertEqual(
            datetime.datetime(2026, 12, 11, 1, 40, 24, 93000),
            container.started_at)
        # Running again says nothing of the code it last ended with.
        self.assertEqual(1, container.exit_code)

    def test_nothing_is_read_under_an_operation(self):
        container = _populate({'State': EXITED, 'RestartCount': 4},
                              task_state=consts.CONTAINER_STOPPING)

        self.assertIsNone(container.restart_count)
        self.assertIsNone(container.finished_at)


class TestTheSyncFindsARestart(base.DriverTestCase):

    def setUp(self):
        super(TestTheSyncFindsARestart, self).setUp()
        with mock.patch.object(docker_driver.DockerDriver,
                               '_get_host_storage_info',
                               return_value=None):
            self.driver = docker_driver.DockerDriver()
        patcher = mock.patch('zun.container.docker.utils.docker_client')
        self.docker = patcher.start().return_value.__enter__.return_value
        self.addCleanup(patcher.stop)
        conf.CONF.set_override('host', 'host1')

    def _sync(self, container, listed_status, inspected):
        listed = obj_utils.get_test_container(
            self.context, status=listed_status, host='host1')
        container.obj_reset_changes()
        self.docker.inspect_container = mock.Mock(return_value=inspected)
        with mock.patch.object(self.driver, 'list',
                               return_value=([listed], [])), \
                mock.patch.object(self.driver, '_watch_wiring'), \
                mock.patch('zun.objects.container.Container.save') as save:
            self.driver.update_containers_states(
                self.context, [container], mock.Mock())
        return save

    def test_running_then_and_now_but_restarted_between(self):
        container = obj_utils.get_test_container(
            self.context, status='Running', host='host1', restart_count=1,
            restart_policy={'Name': 'always', 'MaximumRetryCount': '0'})

        save = self._sync(container, 'Running', {
            'State': {'Running': True, 'ExitCode': 0,
                      'StartedAt': '2026-12-11T01:40:24.093Z',
                      'FinishedAt': '2026-12-11T01:40:12.5Z'},
            'RestartCount': 2})

        self.assertEqual(2, container.restart_count)
        save.assert_called_once_with(self.context, if_unmoved=True)

    def test_one_that_was_not_restarted_is_not_written(self):
        container = obj_utils.get_test_container(
            self.context, status='Running', host='host1', restart_count=2,
            restart_policy={'Name': 'always', 'MaximumRetryCount': '0'},
            # As the record gives it back: whole seconds, with a zone.
            started_at=datetime.datetime(2026, 12, 11, 1, 40, 24,
                                         tzinfo=datetime.timezone.utc))

        save = self._sync(container, 'Running', {
            'State': {'Running': True, 'ExitCode': 0,
                      'StartedAt': '2026-12-11T01:40:24.093Z',
                      'FinishedAt': '0001-01-01T00:00:00Z'},
            'RestartCount': 2})

        save.assert_not_called()

    def test_one_with_no_policy_is_not_asked_after(self):
        container = obj_utils.get_test_container(
            self.context, status='Running', host='host1')

        self._sync(container, 'Running', {})

        self.docker.inspect_container.assert_not_called()


class TestWhatTheHealthcheckFound(base.DriverTestCase):
    """The checks a verdict rests on.

    `unhealthy` and nothing else: what the check printed stayed with
    docker, and a dashboard's health detail was empty (2026-12-11).
    """

    def _health(self, health, **record):
        return _populate({'State': {
            'Status': 'running', 'Running': True, 'ExitCode': 0,
            'StartedAt': '2026-12-11T01:39:28Z',
            'FinishedAt': '0001-01-01T00:00:00Z', 'Health': health}},
            health_log=None, failing_streak=None, **record)

    def _check(self, n, code=0, output='ok'):
        return {'Start': '2026-12-11T01:40:%02d.1Z' % n,
                'End': '2026-12-11T01:40:%02d.3Z' % n,
                'ExitCode': code, 'Output': output}

    def test_each_check_is_kept_as_docker_has_it(self):
        container = self._health({
            'Status': 'unhealthy', 'FailingStreak': 2,
            'Log': [self._check(1), self._check(6, 1, 'no /tmp/ok\n'),
                    self._check(11, 1, 'no /tmp/ok\n')]})

        self.assertEqual('unhealthy', container.health)
        self.assertEqual(2, container.failing_streak)
        self.assertEqual(3, len(container.health_log))
        self.assertEqual({'start': '2026-12-11T01:40:11.1Z',
                          'end': '2026-12-11T01:40:11.3Z',
                          'exit_code': 1, 'output': 'no /tmp/ok\n'},
                         container.health_log[-1])

    def test_the_last_five_and_no_more(self):
        container = self._health({
            'Status': 'healthy', 'FailingStreak': 0,
            'Log': [self._check(n) for n in range(1, 9)]})

        self.assertEqual(
            ['2026-12-11T01:40:%02d.1Z' % n for n in range(4, 9)],
            [check['start'] for check in container.health_log])

    def test_what_a_check_printed_is_kept_to_a_length(self):
        container = self._health({
            'Status': 'healthy', 'FailingStreak': 0,
            'Log': [self._check(1, output='x' * 9000)]})

        self.assertEqual(4096, len(container.health_log[0]['output']))

    def test_a_container_with_no_healthcheck_has_neither(self):
        container = self._health(None)

        self.assertIsNone(container.health_log)
        self.assertIsNone(container.failing_streak)

    def test_checked_and_found_the_same_it_is_not_written_again(self):
        log = [{'start': '2026-12-11T01:40:01.1Z',
                'end': '2026-12-11T01:40:01.3Z', 'exit_code': 0,
                'output': 'ok'}]
        container = obj_utils.get_test_container(
            self.context, status='Running', health='healthy',
            health_log=list(log), failing_streak=0)
        container.obj_reset_changes()
        driver = docker_driver.DockerDriver.__new__(
            docker_driver.DockerDriver)

        driver._populate_health_checks(container, {
            'Status': 'healthy', 'FailingStreak': 0,
            'Log': [self._check(1)]})

        self.assertEqual(set(), container.obj_what_changed())


class TestNoHealthcheckIsNotWrittenAtEveryLook(base.DriverTestCase):
    """A container with no healthcheck has nothing of one to write.

    The column gives an empty list back for the nothing put in it, and
    the runtime says None: the two were taken for different, and every
    show of every container with no healthcheck wrote the row. With
    two nodes of the database written to at once those writes ended
    each other, and the shows were answered 500 (2026-12-23).
    """

    def test_an_empty_list_held_and_none_found_are_the_same(self):
        container = obj_utils.get_test_container(
            self.context, status='Running', health_log=[],
            failing_streak=None)
        container.obj_reset_changes()
        driver = docker_driver.DockerDriver.__new__(
            docker_driver.DockerDriver)

        driver._populate_health_checks(container, None)

        self.assertEqual(set(), container.obj_what_changed())

    def test_checks_that_went_away_are_still_written(self):
        container = obj_utils.get_test_container(
            self.context, status='Running',
            health_log=[{'start': 'a', 'end': 'b', 'exit_code': 0,
                         'output': 'ok'}], failing_streak=0)
        container.obj_reset_changes()
        driver = docker_driver.DockerDriver.__new__(
            docker_driver.DockerDriver)

        driver._populate_health_checks(container, None)

        self.assertIn('health_log', container.obj_what_changed())
        self.assertIsNone(container.health_log)
