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

"""What the runtime did to a container by itself, and how it is told.

A container that ended, was restarted under its policy or ran out of
memory said so to nobody in so many words: the update carried two states
and left the reader to work out which of these had happened, the restart
count stayed with the runtime, and a round of a restart reported the exit
code 0.
"""

import datetime

from zun.common import consts
from zun.compute import notifications
from zun.tests.unit.compute import test_versioned_notifications as base

_data = base._data

ENDED = datetime.datetime(2026, 12, 11, 1, 39, 36, 123456)
STARTED = datetime.datetime(2026, 12, 11, 1, 40, 24, 93000)


class TestWhyAStateChanged(base.VersionedTestCase):

    def _update(self, before, **now):
        container = self._container(**{
            k: v for k, v in now.items()
            if k in ('status', 'task_state', 'exit_code', 'started_at')})
        for field in ('restart_count', 'oom_killed', 'health',
                      'finished_at', 'sequence'):
            setattr(container, field, now.get(field))
        container.obj_reset_changes()
        changes = {k: v for k, v in now.items()
                   if before.get(k, object()) != v}
        notifications.notify_state_change(
            self.context, container, changes,
            before=dict({'task_state': None, 'container_id': 'ddcb39a3fcec',
                         'exit_code': None, 'restart_count': None,
                         'oom_killed': None, 'health': None}, **before))
        if not self.versioned.info.called:
            return None, None
        _name, data = _data(self.versioned.info.call_args)
        return data, data['state_update']['zun_object.data']

    def test_a_process_that_ended_by_itself_exited(self):
        data, moved = self._update(
            {'status': consts.RUNNING}, status=consts.STOPPED, exit_code=3,
            finished_at=ENDED, sequence=7)

        self.assertEqual('exited', moved['reason'])
        self.assertEqual(3, data['exit_code'])
        self.assertEqual(7, data['sequence'])
        # When it ended, not when it was found to have.
        self.assertEqual('2026-12-11T01:39:36.123456Z', data['occurred_at'])
        self.assertEqual(data['occurred_at'], data['finished_at'])

    def test_one_the_runtime_removed_as_it_ended_exited_too(self):
        # `docker run --rm`: running, then gone, and no die to be heard.
        data, moved = self._update(
            {'status': consts.RUNNING}, status=consts.DELETED, exit_code=5,
            finished_at=ENDED, sequence=7)

        self.assertEqual('exited', moved['reason'])
        self.assertEqual(5, data['exit_code'])
        self.assertEqual('2026-12-11T01:39:36.123456Z', data['occurred_at'])

    def test_and_so_does_its_ending_written_after_it_was_marked_gone(self):
        _data_, moved = self._update(
            {'status': consts.DELETED, 'exit_code': 0},
            status=consts.DELETED, exit_code=5, finished_at=ENDED,
            sequence=8)

        self.assertEqual('exited', moved['reason'])

    def test_marked_gone_with_no_ending_known_is_not_yet_an_exit(self):
        _data_, moved = self._update(
            {'status': consts.RUNNING}, status=consts.DELETED, sequence=7)

        self.assertIsNone(moved['reason'])

    def test_a_delete_somebody_asked_for_is_theirs(self):
        _data_, moved = self._update(
            {'status': consts.RUNNING,
             'task_state': consts.CONTAINER_DELETING},
            status=consts.DELETED, finished_at=ENDED, sequence=7)

        self.assertEqual('operation', moved['reason'])

    def test_one_ended_for_want_of_memory_says_so(self):
        data, moved = self._update(
            {'status': consts.RUNNING}, status=consts.STOPPED,
            exit_code=137, oom_killed=True, finished_at=ENDED)

        self.assertEqual('oom', moved['reason'])
        self.assertTrue(data['oom_killed'])

    def test_137_alone_is_not_called_out_of_memory(self):
        data, moved = self._update(
            {'status': consts.RUNNING}, status=consts.STOPPED,
            exit_code=137, oom_killed=None, finished_at=ENDED)

        self.assertEqual('exited', moved['reason'])
        self.assertIsNone(data['oom_killed'])

    def test_a_stop_that_ends_the_process_is_the_stop(self):
        # csp stops a container that owes; that is not the container
        # having exited, and must not be told twice.
        _data_, moved = self._update(
            {'status': consts.RUNNING, 'task_state': 'container_stopping'},
            status=consts.STOPPED, task_state=None, exit_code=143,
            finished_at=ENDED)

        self.assertEqual('operation', moved['reason'])

    def test_a_look_after_a_stop_finds_nothing_to_tell(self):
        data, _moved = self._update(
            {'status': consts.STOPPED, 'exit_code': 143},
            status=consts.STOPPED, exit_code=143, finished_at=ENDED)

        self.assertIsNone(data)

    def test_a_round_of_a_restart_carries_the_code_it_ended_with(self):
        data, moved = self._update(
            {'status': consts.RUNNING}, status=consts.RESTARTING,
            exit_code=1, finished_at=ENDED)

        self.assertEqual('restarting', moved['reason'])
        self.assertEqual(1, data['exit_code'])

    def test_started_again_by_the_runtime_is_counted(self):
        data, moved = self._update(
            {'status': consts.RESTARTING, 'exit_code': 1,
             'restart_count': 1},
            status=consts.RUNNING, exit_code=1, restart_count=2,
            started_at=STARTED)

        self.assertEqual('restarted', moved['reason'])
        self.assertEqual(2, data['restart_count'])
        self.assertEqual(1, data['exit_code'])
        self.assertEqual('2026-12-11T01:40:24.093000Z', data['occurred_at'])

    def test_a_restart_nobody_saw_happen_is_still_told(self):
        # Running at one look and running at the next, restarted between.
        data, moved = self._update(
            {'status': consts.RUNNING, 'restart_count': 2},
            status=consts.RUNNING, restart_count=3, started_at=STARTED)

        self.assertEqual('restarted', moved['reason'])
        self.assertEqual(3, data['restart_count'])

    def test_a_restart_decided_on_is_not_yet_a_restart(self):
        # The runtime had counted the restart and not begun the run: one
        # more restart, the first run's start, the ending just read.
        # Told as `restarted`, a container restarted twice was said to
        # have been three times (production, 2026-12-11).
        first = STARTED - datetime.timedelta(seconds=30)
        data, moved = self._update(
            {'status': consts.RUNNING, 'restart_count': 0,
             'started_at': first, 'finished_at': None},
            status=consts.RUNNING, restart_count=1, exit_code=1,
            started_at=first, finished_at=ENDED)

        self.assertEqual('restarting', moved['reason'])
        self.assertEqual(data['finished_at'], data['occurred_at'])

    def test_that_a_run_ended_is_told_once(self):
        # ...and the look after it, which finds it between runs.
        first = STARTED - datetime.timedelta(seconds=30)
        _data_, moved = self._update(
            {'status': consts.RUNNING, 'restart_count': 1,
             'started_at': first, 'finished_at': ENDED},
            status=consts.RESTARTING, restart_count=1, exit_code=1,
            started_at=first, finished_at=ENDED)

        self.assertIsNone(moved['reason'])

    def test_the_run_after_it_is_the_restart(self):
        first = STARTED - datetime.timedelta(seconds=30)
        again = ENDED + datetime.timedelta(seconds=4)
        data, moved = self._update(
            {'status': consts.RUNNING, 'restart_count': 1,
             'started_at': first, 'finished_at': ENDED},
            status=consts.RUNNING, restart_count=1, exit_code=1,
            started_at=again, finished_at=ENDED)

        self.assertEqual('restarted', moved['reason'])

    def test_running_written_over_stopped_from_an_old_look_is_no_restart(
            self):
        # The row says it ended after the run this writer knows of began.
        _data_, moved = self._update(
            {'status': consts.STOPPED, 'restart_count': 2, 'exit_code': 1,
             'finished_at': STARTED + datetime.timedelta(seconds=10)},
            status=consts.RUNNING, restart_count=2, exit_code=1,
            started_at=STARTED, finished_at=ENDED)

        self.assertIsNone(moved['reason'])

    def test_up_again_after_being_stopped_with_nobody_asking(self):
        # A daemon that came back and honoured `always`: what csp has to
        # see to stop again a container it stopped.
        _data_, moved = self._update(
            {'status': consts.STOPPED}, status=consts.RUNNING,
            started_at=STARTED)

        self.assertEqual('restarted', moved['reason'])

    def test_a_start_somebody_asked_for_is_theirs(self):
        _data_, moved = self._update(
            {'status': consts.STOPPED, 'task_state': 'container_starting'},
            status=consts.RUNNING, task_state=None)

        self.assertEqual('operation', moved['reason'])

    def test_a_healthcheck_that_concluded_otherwise(self):
        data, moved = self._update(
            {'status': consts.RUNNING, 'health': 'starting'},
            status=consts.RUNNING, health='unhealthy')

        self.assertEqual('health', moved['reason'])
        self.assertEqual('unhealthy', data['health'])

    def test_the_same_verdict_again_is_not_told(self):
        data, _moved = self._update(
            {'status': consts.RUNNING, 'health': 'healthy'},
            status=consts.RUNNING, health='healthy')

        self.assertIsNone(data)

    def test_a_resize_has_no_reason_and_a_time_of_its_own(self):
        container = self._container(status=consts.RUNNING)
        notifications.notify_state_change(
            self.context, container, {'cpu': 2.0},
            before={'status': consts.RUNNING, 'task_state': None})

        _name, data = _data(self.versioned.info.call_args)
        self.assertIsNone(data['state_update']['zun_object.data']['reason'])
        self.assertIsNotNone(data['occurred_at'])

    def test_the_payloads_say_they_are_1_1(self):
        notifications.notify_state_change(
            self.context, self._container(status=consts.STOPPED),
            {'status': consts.STOPPED}, before={'status': consts.RUNNING})

        payload = self.versioned.info.call_args[0][2]
        self.assertEqual('1.1', payload['zun_object.version'])
        self.assertEqual(
            '1.1', payload['zun_object.data']['state_update'][
                'zun_object.version'])


class TestARolloutLosesNoRequest(base.VersionedTestCase):
    """An API and a node on different sides of an upgrade still talk.

    Measured: an object one minor version ahead was refused outright,
    IncompatibleObjectVersion, there being nothing to backport it -- so
    every request between the two was lost for as long as a rollout took.
    """

    def _sent(self, version=None, **extra):
        from zun.objects import base as objects_base
        serializer = objects_base.ZunObjectSerializer()
        container = self._container(status=consts.RUNNING)
        primitive = serializer.serialize_entity(self.context, container)
        primitive['zun_object.data'] = dict(primitive['zun_object.data'],
                                            **extra)
        if version:
            primitive['zun_object.version'] = version
        return serializer, primitive, container

    def test_a_newer_minor_version_is_read_for_what_is_known_of_it(self):
        serializer, primitive, container = self._sent(
            version='1.99', a_field_of_next_year=5)

        received = serializer.deserialize_entity(self.context, primitive)

        self.assertEqual(container.uuid, received.uuid)
        self.assertEqual(consts.RUNNING, received.status)
        self.assertEqual(container.VERSION, received.VERSION)

    def test_another_major_version_is_still_refused(self):
        from oslo_versionedobjects import exception as ovo_exception
        serializer, primitive, _container = self._sent(version='2.0')

        self.assertRaises((ovo_exception.IncompatibleObjectVersion,
                           AssertionError),
                          serializer.deserialize_entity, self.context,
                          primitive)

    def test_the_new_fields_ride_under_the_number_an_old_node_takes(self):
        # What makes this change itself safe to roll: restart_count and
        # the rest were added without counting, and an older reader
        # passes over what it does not know when the number is its own.
        from zun import objects
        self.assertEqual('1.52', objects.Container.VERSION)
        self.assertIn('restart_count', objects.Container.fields)

    def test_a_copy_from_an_older_api_has_them_unset_and_is_read(self):
        from zun.container.docker import driver as docker_driver
        from zun import objects
        container = objects.Container(self.context, task_state=None,
                                      status=consts.RUNNING)
        driver = docker_driver.DockerDriver.__new__(
            docker_driver.DockerDriver)

        driver._populate_what_the_runtime_did(container, {
            'State': {'Running': False, 'ExitCode': 3,
                      'FinishedAt': '2026-12-11T01:39:36.5Z'},
            'RestartCount': 0, 'HostConfig': {'Runtime': 'kata'}}, False)

        self.assertEqual(0, container.restart_count)
        self.assertEqual(ENDED.replace(microsecond=500000),
                         container.finished_at)
