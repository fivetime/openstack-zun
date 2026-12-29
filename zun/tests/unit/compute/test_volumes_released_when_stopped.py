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

"""A volume attached at the start is let go when its container has stopped.
"""

from unittest import mock

from zun.common import consts
from zun.common import utils as zun_utils
from zun.compute import manager
from zun.compute import runtime_watch
import zun.conf
from zun import objects
from zun.tests import base
from zun.tests.unit.container.fake_driver import FakeDriver
from zun.tests.unit.db import utils
from zun.volume import at_start


def _volmap(waits=True, connected=True):
    volmap = mock.Mock(volume_provider='cinder', cinder_volume_id='vol-1',
                       contents=at_start.options() if waits else None,
                       connection_info='{"data": {}}' if connected else None,
                       auto_remove=False, volume_id=7)
    volmap.volume.uuid = 'record'
    return volmap


class TestReleased(base.TestCase):

    def setUp(self):
        super(TestReleased, self).setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        zun.conf.CONF.set_override('capsule_driver', 'fake')
        p = mock.patch('zun.scheduler.client.report.SchedulerReportClient')
        p.start()
        self.addCleanup(p.stop)
        self.manager = manager.Manager()
        self.container = objects.Container(
            self.context, **utils.get_test_container(status='Running'))
        for name in ('detach_volume', 'stop', 'uses_block_passthrough',
                     'show', 'part_from_volumes'):
            p = mock.patch.object(FakeDriver, name, create=True)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)
        self.uses_block_passthrough.return_value = True
        self.stop.side_effect = self._stopped
        for target, name in ((objects.Container, 'save'),
                             (objects.VolumeMapping, 'count')):
            p = mock.patch.object(target, name)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)
        self.count.return_value = 1
        p = mock.patch.object(FakeDriver, 'releases_volumes_of_stopped',
                              True, create=True)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(manager.notifications, 'lifecycle')
        p.start()
        self.addCleanup(p.stop)

    @staticmethod
    def _stopped(context, container, timeout, **kwargs):
        container.status = consts.STOPPED
        return container

    def _stop(self, *volmaps):
        with mock.patch.object(objects.VolumeMapping, 'list_by_container',
                               return_value=list(volmaps)), \
                mock.patch.object(self.manager, '_last_reading',
                                  return_value=None):
            # Without the wrappers that write the action's record.
            stop = zun_utils.get_wrapped_function(
                manager.Manager._do_container_stop)
            try:
                stop(self.manager, self.context, self.container, 10)
            except Exception as e:
                self.failed = e

    def test_it_waits_for_the_next_start_again(self):
        volmap = _volmap()

        self._stop(volmap)

        self.detach_volume.assert_called_once_with(mock.ANY, volmap)
        self.assertIsNone(volmap.connection_info)
        volmap.save.assert_called_once()
        volmap.destroy.assert_not_called()
        self.assertTrue(at_start.waiting(volmap))

    def test_the_driver_parts_the_container_from_them_first(self):
        # Where the machine outlives the container, the device is still
        # plugged into it until the driver has put the machine away.
        order = []
        self.part_from_volumes.side_effect = (
            lambda *a: order.append('part'))
        self.detach_volume.side_effect = (
            lambda *a: order.append('detach'))

        self._stop(_volmap(), _volmap())

        self.assertEqual(['part', 'detach', 'detach'], order)
        self.part_from_volumes.assert_called_once_with(
            mock.ANY, self.container)

    def test_a_container_with_none_to_let_go_is_left_as_it_stopped(self):
        self._stop(_volmap(waits=False), _volmap(connected=False))

        self.part_from_volumes.assert_not_called()

    def test_nor_is_one_with_none_where_its_machine_ended_with_it(self):
        self._stop()

        self.part_from_volumes.assert_not_called()

    def test_one_with_none_is_put_away_where_its_machine_goes_on(self):
        """A stopped container kept its VM: 200 MB, and it answered a ping."""
        with mock.patch.object(FakeDriver, 'machine_outlives_container',
                               True, create=True):
            self._stop()
            self._stop(_volmap(waits=False))
            self.part_from_volumes.side_effect = Exception('would not')
            self._stop()

        self.assertEqual(3, self.part_from_volumes.call_count)
        self.detach_volume.assert_not_called()
        self.assertEqual(consts.STOPPED, self.container.status)
        self.assertFalse(hasattr(self, 'failed'))

    def test_one_that_ended_by_itself_is_put_away_too(self):
        with mock.patch.object(FakeDriver, 'machine_outlives_container',
                               True, create=True):
            self._exited(policy={'Name': 'always',
                                 'MaximumRetryCount': '0'})
            self._exited(status=consts.RUNNING)
            self._exited(auto_remove=True)
            self.part_from_volumes.assert_not_called()

            self._exited()

        self.part_from_volumes.assert_called_once()

    def test_one_the_driver_could_not_part_from_keeps_them(self):
        self.part_from_volumes.side_effect = Exception('sandbox would not')
        volmap = _volmap()

        self._stop(volmap)

        self.detach_volume.assert_not_called()
        self.assertIsNotNone(volmap.connection_info)
        self.assertEqual(consts.STOPPED, self.container.status)
        self.assertFalse(hasattr(self, 'failed'))

    def test_only_one_that_was_attached_at_a_start(self):
        self._stop(_volmap(waits=False), _volmap(connected=False))

        self.detach_volume.assert_not_called()

    def test_only_one_the_node_never_mounted(self):
        # Unmounted under a container that is still there, its bind source
        # is a directory of the node's that the next start would write to.
        self.uses_block_passthrough.return_value = False
        volmap = _volmap()

        self._stop(volmap)

        self.detach_volume.assert_not_called()
        self.assertIsNotNone(volmap.connection_info)

    def test_not_under_a_driver_that_keeps_the_machine_running(self):
        with mock.patch.object(FakeDriver, 'releases_volumes_of_stopped',
                               False, create=True):
            self._stop(_volmap())

        self.detach_volume.assert_not_called()

    def test_one_that_cannot_be_let_go_is_kept_and_the_stop_stands(self):
        self.detach_volume.side_effect = Exception('device still open')
        volmap = _volmap()

        self._stop(volmap)

        self.assertIsNotNone(volmap.connection_info)
        self.assertEqual(consts.STOPPED, self.container.status)

    def test_a_stop_that_failed_lets_nothing_go(self):
        self.stop.side_effect = Exception('runtime said no')

        self._stop(_volmap())

        self.detach_volume.assert_not_called()

    def _exited(self, status=consts.STOPPED, task_state=None, policy=None,
                auto_remove=False):
        fresh = objects.Container(
            self.context, **utils.get_test_container(
                status=status, task_state=task_state,
                restart_policy=policy or {}, auto_remove=auto_remove))
        volmap = _volmap()
        with mock.patch.object(objects.VolumeMapping, 'list_by_container',
                               return_value=[volmap]), \
                mock.patch.object(self.manager, '_fresh_record',
                                  return_value=fresh):
            self.manager._release_after_exit(self.context, fresh.uuid)
        return volmap

    def test_one_that_ended_by_itself_lets_go_too(self):
        volmap = self._exited()

        self.detach_volume.assert_called_once_with(mock.ANY, volmap)
        self.assertIsNone(volmap.connection_info)

    def test_not_one_the_runtime_may_start_again(self):
        self._exited(policy={'Name': 'always', 'MaximumRetryCount': '0'})
        self._exited(policy={'Name': 'on-failure',
                             'MaximumRetryCount': '3'})

        self.detach_volume.assert_not_called()

    def test_not_one_that_is_running_again_or_being_worked_on(self):
        self._exited(status=consts.RUNNING)
        self._exited(task_state=consts.CONTAINER_STARTING)
        # Deleted with all it has, by what removes it.
        self._exited(auto_remove=True)

        self.detach_volume.assert_not_called()


class TestTheWatchSaysSo(base.TestCase):

    def setUp(self):
        super(TestTheWatchSaysSo, self).setUp()
        self.driver = mock.Mock()
        self.ended = mock.Mock()
        self.watch = runtime_watch.RuntimeWatch(self.driver, 'node1',
                                                ended=self.ended)
        self.container = mock.Mock(host='node1', task_state=None,
                                   status=consts.RUNNING, exit_code=0,
                                   auto_remove=False, uuid='u-1')
        self.container.obj_what_changed.return_value = {'status'}
        patcher = mock.patch.object(runtime_watch.objects.Container,
                                    'get_by_uuid',
                                    return_value=self.container)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _die(self, becomes):
        def show(context, container):
            container.status = becomes
        self.driver.show.side_effect = show
        self.watch.heard(mock.sentinel.context,
                         {'uuid': 'u-1', 'action': 'die', 'time': 1.0,
                          'exit_code': 0})

    def test_when_a_container_is_found_stopped(self):
        self._die(consts.STOPPED)

        self.ended.assert_called_once_with(mock.sentinel.context, 'u-1')

    def test_not_when_it_is_coming_back(self):
        self._die(consts.RESTARTING)

        self.ended.assert_not_called()

    def test_what_it_is_told_to_do_cannot_stop_it(self):
        self.ended.side_effect = Exception('boom')

        self._die(consts.STOPPED)


class TestFoundStoppedByTheSweep(base.TestCase):
    """A driver with no events to listen to learns of an exit by looking."""

    def setUp(self):
        super(TestFoundStoppedByTheSweep, self).setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        zun.conf.CONF.set_override('capsule_driver', 'fake')
        p = mock.patch('zun.scheduler.client.report.SchedulerReportClient')
        p.start()
        self.addCleanup(p.stop)
        self.manager = manager.Manager()
        self.ran = mock.Mock(uuid='ran', status=consts.RUNNING)
        self.was = mock.Mock(uuid='was', status=consts.STOPPED)
        self.runs = mock.Mock(uuid='runs', status=consts.RUNNING)

        self.elsewhere = []
        p = mock.patch.object(
            manager.utils, 'spawn_worker',
            side_effect=lambda f, *a: self.elsewhere.append((f, a)))
        p.start()
        self.addCleanup(p.stop)

    def test_the_sweep_does_not_wait_for_it(self):
        """A machine takes seconds to stop, and restarts wait on the sweep."""
        with mock.patch.object(objects.Capsule, 'list_by_host',
                               return_value=[]), \
                mock.patch.object(objects.Container, 'list_by_host',
                                  return_value=[self.was]), \
                mock.patch.object(FakeDriver, 'update_containers_states',
                                  create=True), \
                mock.patch.object(self.manager, '_release_after_exit') as m:
            self.manager.sync_container_state(self.context)
            m.assert_not_called()
            self.assertEqual(1, len(self.elsewhere))

    def _sweep(self, look=None, failing=None):
        with mock.patch.object(objects.Capsule, 'list_by_host',
                               return_value=[]), \
                mock.patch.object(objects.Container, 'list_by_host',
                                  return_value=[self.ran, self.was,
                                                self.runs]), \
                mock.patch.object(FakeDriver, 'update_containers_states',
                                  create=True, side_effect=look), \
                mock.patch.object(self.manager, '_release_after_exit',
                                  side_effect=failing) as m:
            self.manager.sync_container_state(self.context)
            while self.elsewhere:
                func, args = self.elsewhere.pop()
                func(*args)
        return sorted(c[0][1] for c in m.call_args_list)

    def _exits(self, context, containers, manager):
        self.ran.status = consts.STOPPED

    def test_one_it_finds_stopped_is_looked_at_for_its_volumes(self):
        self.assertEqual(['was'], self._sweep())
        self.assertEqual(['ran'], self._sweep(self._exits))

    def test_once_for_as_long_as_it_stays_stopped(self):
        self._sweep(self._exits)

        self.assertEqual([], self._sweep())

    def test_and_again_when_it_has_run_since(self):
        self._sweep(self._exits)
        self.ran.status = consts.RUNNING
        self._sweep()

        self.assertEqual(['ran'], self._sweep(self._exits))

    def test_not_by_the_change_which_another_may_have_recorded(self):
        # Asking after a container brings its record up to date.
        self._sweep()
        self.ran.status = consts.STOPPED

        self.assertEqual(['ran'], self._sweep())

    def test_one_whose_release_failed_does_not_end_the_sweep(self):
        with mock.patch.object(manager.LOG, 'warning'):
            looked = self._sweep(self._exits, failing=Exception('x'))

        self.assertEqual(['ran', 'was'], looked)
