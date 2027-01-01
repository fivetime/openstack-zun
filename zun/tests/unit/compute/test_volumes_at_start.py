# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.


"""A volume asked for with attach_at_start (API 1.72)."""

from unittest import mock

from cinderclient import exceptions as cinder_exception

from zun.common import consts
from zun.common import exception
from zun.compute import manager
from zun.compute import reasons
import zun.conf
from zun import objects
from zun.tests import base
from zun.tests.unit.container.fake_driver import FakeDriver
from zun.tests.unit.db import utils
from zun.volume import at_start
from zun.volume import cinder_workflow
from zun.volume import driver as volume_driver

OTHER = '3f1c8a52-7d0e-4b69-9a3c-5e2f7b1d8c40'


def _volmap(waits=True, connected=False, volume_id='vol-1'):
    volmap = mock.Mock(volume_provider='cinder', cinder_volume_id=volume_id,
                       contents=at_start.options() if waits else None,
                       connection_info='{}' if connected else None,
                       auto_remove=False, volume_id=7)
    volmap.volume.uuid = 'record'
    return volmap


class TestWaiting(base.TestCase):

    def test_until_it_is_connected(self):
        self.assertTrue(at_start.waiting(_volmap()))
        self.assertFalse(at_start.waiting(_volmap(connected=True)))

    def test_only_what_asked_for_it(self):
        self.assertFalse(at_start.waiting(_volmap(waits=False)))
        for contents in ('{"fsGroup": 1}', 'text', '[]', ''):
            volmap = _volmap()
            volmap.contents = contents
            self.assertFalse(at_start.waiting(volmap), contents)
        contents_file = _volmap()
        contents_file.volume_provider = 'local'
        self.assertFalse(at_start.waiting(contents_file))


class TestRefusedBeforeTheStart(base.TestCase):

    def _start(self, volume, holder=None):
        container = objects.Container(self.context,
                                      **utils.get_test_container())
        get = (mock.Mock(side_effect=exception.ContainerNotFound(
            container=OTHER)) if holder is None
            else mock.Mock(return_value=holder))
        with mock.patch.object(at_start, 'waiting_of',
                               return_value=[_volmap()]), \
                mock.patch.object(at_start.cinder_api, 'CinderAPI') as api, \
                mock.patch.object(objects.Container, 'get_by_uuid', get):
            if isinstance(volume, Exception):
                api.return_value.get.side_effect = volume
            else:
                api.return_value.get.return_value = volume
            at_start.refuse_if_held(self.context, container)

    def _volume(self, *holders, **kwargs):
        return mock.Mock(id='vol-1', attachments=[
            {'server_id': h} for h in holders],
            multiattach=kwargs.get('multiattach', False))

    def test_one_that_is_free_is_started(self):
        self._start(self._volume())

    def test_one_that_is_held_is_not(self):
        for holder in (mock.Mock(status=consts.RUNNING, task_state=None),
                       mock.Mock(status=consts.STOPPED, task_state=None),
                       None):
            self.assertRaises(exception.VolumeInUse, self._start,
                              self._volume(OTHER), holder)

    def test_one_whose_holder_is_going_is_waited_for(self):
        for holder in (
                mock.Mock(status=consts.DELETED, task_state=None),
                mock.Mock(status=consts.DELETING, task_state=None),
                mock.Mock(status=consts.STOPPED,
                          task_state=consts.CONTAINER_DELETING)):
            self._start(self._volume(OTHER), holder)

    def test_one_that_may_be_shared_is_started(self):
        self._start(self._volume(OTHER, multiattach=True))

    def test_one_that_is_gone_is_said(self):
        self.assertRaises(exception.VolumeNotFound, self._start,
                          cinder_exception.NotFound(404))


class TestOnTheNode(base.TestCase):

    def setUp(self):
        super(TestOnTheNode, self).setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        zun.conf.CONF.set_override('capsule_driver', 'fake')
        p = mock.patch('zun.scheduler.client.report.SchedulerReportClient')
        p.start()
        self.addCleanup(p.stop)
        self.manager = manager.Manager()
        self.container = objects.Container(
            self.context, **utils.get_test_container(status='Created'))
        for name in ('attach_volume', 'detach_volume', 'is_volume_available',
                     'forget_volume', 'start', 'reboot'):
            p = mock.patch.object(FakeDriver, name, create=True)
            setattr(self, name, p.start())
            self.addCleanup(p.stop)
        p = mock.patch.object(objects.Container, 'save')
        p.start()
        self.addCleanup(p.stop)
        self.is_volume_available.return_value = (True, False)

    def _waiting(self, *volmaps):
        p = mock.patch.object(at_start, 'waiting_of',
                              return_value=list(volmaps))
        p.start()
        self.addCleanup(p.stop)

    def test_the_create_leaves_it_alone(self):
        waits, now = _volmap(), _volmap(waits=False, volume_id='vol-2')
        requested = {self.container.uuid: [waits, now]}
        self.manager._wait_for_volumes_available(self.context, requested,
                                                 self.container)
        self.is_volume_available.assert_called_once_with(mock.ANY, now)
        self.manager._attach_volumes(self.context, self.container, requested)
        self.attach_volume.assert_called_once_with(
            mock.ANY, now, container=self.container)
        # It has its record, which the start reads.
        waits.create.assert_called_once()

    def test_the_start_attaches_it_first(self):
        volmap = _volmap()
        self._waiting(volmap)
        order = mock.Mock()
        order.attach_mock(self.attach_volume, 'attach')
        order.attach_mock(self.start, 'start')
        self.start.return_value = self.container
        with mock.patch.object(manager.time, 'sleep') as sleep:
            self.is_volume_available.side_effect = [
                (False, False), (False, False), (True, False)]
            self.manager._attach_volumes_at_start(self.context,
                                                  self.container)
            self.assertEqual(2, sleep.call_count)
        self.is_volume_available.side_effect = None
        order.reset_mock()
        with mock.patch.object(manager.notifications, 'lifecycle'), \
                mock.patch.object(objects.ContainerActionEvent,
                                  'event_start'), \
                mock.patch.object(objects.ContainerActionEvent,
                                  'event_finish'):
            self.manager._do_container_start(self.context, self.container)
            self.assertEqual(['attach', 'start'],
                             [c[0] for c in order.mock_calls[:2]])
            self.manager._do_container_reboot(self.context, self.container,
                                              10)
        self.assertEqual(2, self.attach_volume.call_count)

    def test_one_that_stays_held_leaves_the_container_startable(self):
        self._waiting(_volmap())
        self.is_volume_available.return_value = (False, False)
        self.config(timeout_wait_volume_available=0, group='volume')
        with mock.patch.object(self.manager, '_fail_container') as failed:
            self.assertRaises(exception.VolumeInUse,
                              self.manager._attach_volumes_at_start,
                              self.context, self.container)
            failed.assert_not_called()
        self.assertEqual('Created', self.container.status)
        self.assertIn('is still in use', self.container.status_reason)
        self.attach_volume.assert_not_called()

    def test_one_that_goes_with_its_failure_does_not_wait_to_start(self):
        # Production, 2027-01-01: `docker run --rm` on a volume another
        # container had was refused and left its container behind, and
        # the client, which waits for an auto-remove container to be
        # gone, waited for good.
        self._waiting(_volmap())
        self.is_volume_available.return_value = (False, False)
        self.config(timeout_wait_volume_available=0, group='volume')
        self.container.auto_remove = True
        with mock.patch.object(self.manager, '_fail_container') as failed:
            self.assertRaises(exception.VolumeInUse,
                              self.manager._attach_volumes_at_start,
                              self.context, self.container)
        failed.assert_called_once_with(self.context, self.container,
                                       mock.ANY)
        self.assertIn('is still in use', failed.call_args[0][2])

    def test_one_that_another_took_first_is_told_at_once(self):
        # Two started together both see it free, and one of them reserves
        # it: that one runs with it now, and a wait would be for nothing.
        self._waiting(_volmap())
        self.attach_volume.side_effect = exception.VolumeInUse(volume='v')
        with mock.patch.object(manager.time, 'sleep') as sleep:
            self.assertRaises(exception.VolumeInUse,
                              self.manager._attach_volumes_at_start,
                              self.context, self.container)
        sleep.assert_not_called()
        self.assertIn('is still in use', self.container.status_reason)

    def test_an_attach_that_failed_is_not_taken_for_one_that_did_not(self):
        volmap = _volmap()
        self._waiting(volmap)

        def fails(*_args, **_kwargs):
            volmap.connection_info = '{}'
            raise RuntimeError('rbd: /dev/secret')
        self.attach_volume.side_effect = fails
        self.assertRaises(RuntimeError,
                          self.manager._attach_volumes_at_start,
                          self.context, self.container)
        self.assertIsNone(volmap.connection_info)
        volmap.save.assert_called_once()
        self.assertEqual(reasons.VOLUME_NOT_ATTACHED,
                         self.container.status_reason)

    def test_a_removal_does_not_take_it_from_who_has_it(self):
        volmap = _volmap()
        with mock.patch.object(objects.VolumeMapping, 'list_by_container',
                               return_value=[volmap]), \
                mock.patch.object(objects.VolumeMapping,
                                  'list_by_cinder_volume',
                                  return_value=[volmap]), \
                mock.patch.object(objects.VolumeMapping, 'count',
                                  return_value=1):
            self.manager._detach_volumes(self.context, self.container)
        self.detach_volume.assert_not_called()
        self.forget_volume.assert_called_once_with(self.context, volmap)
        volmap.destroy.assert_called_once()

    def test_a_restart_of_the_service_does_not_attach_it(self):
        with mock.patch.object(objects.VolumeMapping, 'list_by_container',
                               return_value=[_volmap()]):
            self.manager._remount_volume(self.context, self.container)
        self.attach_volume.assert_not_called()


class TestOneNodeTwoContainers(base.TestCase):

    def test_the_connection_is_not_kept_for_one_that_waits(self):
        with mock.patch.object(cinder_workflow.cinder, 'CinderAPI'):
            workflow = cinder_workflow.CinderWorkflow(self.context)
        here = zun.conf.CONF.host
        attached, waits = _volmap(connected=True), _volmap()
        attached.host = waits.host = here
        second = _volmap(connected=True)
        second.host = here
        for mappings, kept in (([attached, waits], False),
                               ([attached, second], True)):
            with mock.patch.object(objects.VolumeMapping,
                                   'list_by_cinder_volume',
                                   return_value=mappings):
                self.assertEqual(kept, workflow._volume_connection_keep(
                    self.context, 'vol-1'))

    def test_the_source_is_there_for_the_create_and_goes(self):
        cinder = volume_driver.Cinder()
        with mock.patch.object(volume_driver, 'passthrough') as passed:
            self.assertIs(passed.make_source.return_value,
                          cinder.passthrough_source(self.context, _volmap()))
            passed.source_path.assert_not_called()
            cinder.passthrough_source(self.context, _volmap(connected=True))
            passed.make_source.assert_called_once_with('record')
            cinder.forget(self.context, _volmap())
            passed.unregister.assert_called_once_with('record')
