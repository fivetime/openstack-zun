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

"""What the host a capsule was moved to does of the move.

It attaches the capsule's volumes and makes it, from its records. What
fails is tried again and nothing is deleted for it: every volume here
holds what its owner wrote. Given up, it is unmade, and written off only
once its volumes are let go.
"""

from unittest import mock

from oslo_utils import uuidutils

from zun.common import consts
from zun.common import exception
from zun.compute import manager
from zun.compute import reasons
import zun.conf
from zun.db import api as dbapi
from zun.db.sqlalchemy import api as sqlalchemy_api
from zun.db.sqlalchemy import models
from zun import objects
from zun.tests.unit.db import base
from zun.tests.unit.db import utils

OFF = 'node-off'
HERE = None


class TestAMovedCapsuleIsMadeHere(base.DbTestCase):

    def setUp(self):
        super().setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        with mock.patch(
                'zun.scheduler.client.report.SchedulerReportClient'):
            self.manager = manager.Manager()
        global HERE
        HERE = self.manager.host
        self.driver = self.manager.capsule_driver = mock.Mock()
        self.manager.driver = self.driver
        patch = mock.patch('zun.common.utils.spawn_n',
                           side_effect=lambda f, *a, **k: f(*a, **k))
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch('zun.compute.notifications.notify')
        self.notify = patch.start()
        self.addCleanup(patch.stop)

        self.uuid = uuidutils.generate_uuid()
        row = utils.create_test_container(
            context=self.context, uuid=self.uuid, name='cap', host=HERE,
            container_id=None, status=consts.REBUILDING,
            container_type=consts.TYPE_CAPSULE)
        self.member = utils.create_test_container(
            context=self.context, uuid=uuidutils.generate_uuid(), name='m',
            host=HERE, capsule_id=row['id'],
            container_type=consts.TYPE_CAPSULE_CONTAINER)
        with sqlalchemy_api._session_for_write() as session:
            session.add(models.ContainerMove(
                uuid=uuidutils.generate_uuid(), resource_uuid=self.uuid,
                resource_type='capsule', source_host=OFF, dest_host=HERE,
                source_container_id='old', status='rebuilding',
                under_way=self.uuid))
        self.move = dbapi.move_under_way(self.context, self.uuid)

    def _capsule(self):
        return objects.Capsule.get_by_uuid(self.context, self.uuid)

    def _move(self):
        return dbapi.get_move(self.context, self.move['uuid'])

    def _volume(self, host=None, connection_info=None, auto_remove=True):
        volume = utils.create_test_volume(
            context=self.context, uuid=uuidutils.generate_uuid(),
            cinder_volume_id=uuidutils.generate_uuid(), host=host,
            volume_provider='cinder', connection_info=connection_info,
            auto_remove=auto_remove)
        utils.create_test_volume_mapping(
            context=self.context, uuid=uuidutils.generate_uuid(),
            container_uuid=self.member['uuid'], volume_id=volume['id'])

    def _mapping(self):
        return objects.VolumeMapping.list_by_container(
            self.context, self.member['uuid'])[0]

    def _told(self):
        self.manager.capsule_move(self.context, self._capsule(),
                                  self.move['uuid'])

    def test_deleted_what_a_move_let_go_of_is_not_let_go_again(self):
        # Written off after a move: Cinder has no attachment of it left,
        # and to end one is refused, which failed the delete.
        self._volume(host=None, connection_info=None, auto_remove=False)
        member = self._capsule().containers[0]

        self.manager._detach_volume(self.context, member, self._mapping())

        self.driver.detach_volume.assert_not_called()
        self.assertEqual([], objects.VolumeMapping.list_by_container(
            self.context, self.member['uuid']))

    def test_who_deletes_for_a_host_that_is_off_says_who_it_is(self):
        # The client sends the context it was made with, and none of its
        # own: made with none, the message could not be sent.
        with mock.patch.object(manager.compute_rpcapi, 'API') as client, \
                mock.patch.object(manager.move.Mover,
                                  'delete_what_was_to_be') as look:
            self.manager.delete_for_hosts_that_are_off(self.context)

        made_with = client.call_args[1]['context']
        self.assertIsNotNone(made_with)
        look.assert_called_once_with(made_with)

    def test_what_another_host_attached_is_not_taken_down_here(self):
        # Deleted here for a host that is off: a volume that host made on
        # its own disk, or mounted itself, is not here to be removed.
        volume = utils.create_test_volume(
            context=self.context, uuid=uuidutils.generate_uuid(),
            host='the-host-that-is-off', volume_provider='local')
        utils.create_test_volume_mapping(
            context=self.context, uuid=uuidutils.generate_uuid(),
            container_uuid=self.member['uuid'], volume_id=volume['id'])
        member = self._capsule().containers[0]

        self.manager._detach_volume(self.context, member, self._mapping())

        self.driver.detach_volume.assert_not_called()
        self.assertEqual([], objects.VolumeMapping.list_by_container(
            self.context, self.member['uuid']))

    def test_told_its_scheduling_changed_it_reports_at_once(self):
        with mock.patch.object(self.manager,
                               '_get_resource_tracker') as tracker:
            self.manager.scheduling_changed(self.context)
        tracker.return_value.report_scheduling \
            .assert_called_once_with(self.context)

    def test_its_volumes_are_attached_and_then_it_is_made(self):
        self._volume()
        order = mock.Mock()
        order.attach_mock(self.driver.attach_volume, 'attach')
        order.attach_mock(self.driver.make_moved, 'make')

        self._told()

        self.assertEqual(['attach', 'make'],
                         [call[0] for call in order.mock_calls])
        self.assertEqual(HERE, self._mapping().host)
        move = self._move()
        self.assertEqual('done', move['status'])
        self.assertIsNotNone(move['finished_at'])
        self.assertIsNone(dbapi.move_under_way(self.context, self.uuid))
        self.notify.assert_called_once_with(
            mock.ANY, mock.ANY, 'evacuate', 'end', host=HERE)

    def test_what_fails_is_left_to_be_tried_again_and_nothing_deleted(self):
        self._volume()
        self.driver.attach_volume.side_effect = RuntimeError('no route')

        self._told()

        move = self._move()
        self.assertEqual('rebuilding', move['status'])
        self.assertEqual(reasons.NOT_REBUILT, move['detail'])
        capsule = self._capsule()
        self.assertEqual(consts.REBUILDING, capsule.status)
        self.assertEqual(reasons.NOT_REBUILT, capsule.status_reason)
        # A volume made for it holds what was written to it since.
        self.driver.delete_volume.assert_not_called()
        self.assertEqual(1, len(objects.VolumeMapping.list_by_container(
            self.context, self.member['uuid'])))
        self.driver.make_moved.assert_not_called()
        self.notify.assert_not_called()

    def _named(self, name):
        with sqlalchemy_api._session_for_write() as session:
            session.query(models.Container).filter_by(uuid=self.uuid).update(
                {'failed_container': name,
                 'status_reason': reasons.NOT_REBUILT})

    def test_the_container_it_failed_on_is_written(self):
        self.driver.make_moved.side_effect = reasons.failed_on(
            RuntimeError('will not start'), 'web')

        self._told()

        self.assertEqual('web', self._capsule().failed_container)

    def test_the_name_goes_when_the_next_try_fails_on_none(self):
        """With the same reason as before: the name is written all the same."""
        self._named('web')
        self.driver.make_moved.side_effect = RuntimeError('no address')

        self._told()

        capsule = self._capsule()
        self.assertEqual(reasons.NOT_REBUILT, capsule.status_reason)
        self.assertIsNone(capsule.failed_container)

    def test_the_name_goes_once_it_is_made(self):
        self._named('web')

        self._told()

        self.assertEqual('done', self._move()['status'])

    def test_what_no_try_will_mend_names_its_container_too(self):
        self._volume(host=HERE, connection_info='{"data": {}}')
        self.driver.make_moved.side_effect = reasons.failed_on(
            exception.ImageNotFound(image='gone:1'), 'web')

        self._told()

        capsule = self._capsule()
        self.assertEqual(consts.ERROR, capsule.status)
        self.assertEqual('web', capsule.failed_container)

    def test_what_no_try_will_mend_ends_the_move_as_an_error(self):
        self._volume(host=HERE, connection_info='{"data": {}}')
        self.driver.make_moved.side_effect = exception.ImageNotFound(
            image='gone:1')

        self._told()

        move = self._move()
        self.assertEqual('error', move['status'])
        self.assertEqual('move.cannot-be-made', move['reason'])
        self.assertEqual(reasons.IMAGE_NOT_FOUND, move['detail'])
        self.assertIsNotNone(move['finished_at'])
        capsule = self._capsule()
        self.assertEqual(consts.ERROR, capsule.status)
        self.assertEqual(reasons.IMAGE_NOT_FOUND, capsule.status_reason)
        # Written off holding nothing, and with nothing deleted.
        self.driver.unmake_moved.assert_called_once()
        self.driver.detach_volume.assert_called_once()
        self.driver.delete_volume.assert_not_called()
        self.manager.reportclient.delete_allocation_for_container. \
            assert_called_once_with(mock.ANY, self.uuid)

    def test_not_ended_as_an_error_while_a_volume_is_not_let_go(self):
        self._volume(host=HERE, connection_info='{"data": {}}')
        self.driver.make_moved.side_effect = exception.ImageNotFound(
            image='gone:1')
        self.driver.detach_volume.side_effect = RuntimeError('busy')

        self._told()

        self.assertEqual('rebuilding', self._move()['status'])
        self.assertEqual(consts.REBUILDING, self._capsule().status)

    def test_tried_again_what_an_earlier_try_attached_is_not_again(self):
        self._volume(host=HERE, connection_info='{"data": {}}')

        self._told()

        self.driver.attach_volume.assert_not_called()
        self.driver.make_moved.assert_called_once()
        self.assertEqual('done', self._move()['status'])

    def test_told_while_a_try_is_under_way_nothing_is_started(self):
        self.manager._moving_in.add(self.uuid)

        self._told()

        self.driver.make_moved.assert_not_called()

    def test_a_move_to_another_host_is_not_this_hosts(self):
        dbapi.update_move(self.context, self.move['uuid'],
                          {'dest_host': 'node-3'})

        self._told()

        self.driver.make_moved.assert_not_called()
        self.assertEqual('rebuilding', self._move()['status'])

    def test_a_restart_goes_on_with_it(self):
        with mock.patch.object(objects.Capsule, 'list_by_host',
                               return_value=[self._capsule()]):
            self.manager._resume_capsules(self.context)

        self.driver.make_moved.assert_called_once()
        # Not as a create that died: that would take its ports with it.
        self.driver.resume_capsule.assert_not_called()
        self.assertEqual('done', self._move()['status'])

    def _given_up(self):
        dbapi.update_move(self.context, self.move['uuid'],
                          {'status': 'abandoning'})
        self.manager.capsule_move_abandon(self.context, self._capsule(),
                                          self.move['uuid'])

    def test_given_up_it_is_unmade_and_written_off(self):
        self._volume(host=HERE, connection_info='{"data": {}}')

        self._given_up()

        self.driver.abandon_create.assert_called_once_with(self.uuid)
        self.driver.unmake_moved.assert_called_once()
        self.driver.detach_volume.assert_called_once()
        self.driver.delete_volume.assert_not_called()
        self.manager.reportclient.delete_allocation_for_container. \
            assert_called_once_with(mock.ANY, self.uuid)
        capsule = self._capsule()
        self.assertEqual(consts.ERROR, capsule.status)
        self.assertEqual(reasons.NOT_MOVED, capsule.status_reason)
        self.assertEqual('abandoned', self._move()['status'])
        mapping = self._mapping()
        self.assertIsNone(mapping.connection_info)
        self.assertIsNone(mapping.host)
        self.driver.forget_abandoned.assert_called_once_with(self.uuid)

    def test_not_written_off_while_a_volume_is_not_let_go(self):
        self._volume(host=HERE, connection_info='{"data": {}}')
        self.driver.detach_volume.side_effect = RuntimeError('busy')

        self._given_up()

        move = self._move()
        self.assertEqual('abandoning', move['status'])
        self.assertIn('busy', move['detail'])
        self.assertEqual(consts.REBUILDING, self._capsule().status)
        self.assertIsNotNone(self._mapping().connection_info)
        self.driver.forget_abandoned.assert_called_once_with(self.uuid)

    def test_given_up_it_is_not_made(self):
        dbapi.update_move(self.context, self.move['uuid'],
                          {'status': 'abandoning'})

        self._told()

        self.driver.make_moved.assert_not_called()


class TestAMovedContainerIsMadeHere(base.DbTestCase):
    """A container of its own, moved here: made from its record and
    started, with the ports and the volumes it had.
    """

    def setUp(self):
        super().setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        with mock.patch(
                'zun.scheduler.client.report.SchedulerReportClient'):
            self.manager = manager.Manager()
        self.here = self.manager.host
        self.driver = self.manager.driver = mock.Mock()
        # A driver of containers, to the manager that asks.
        self.driver.__class__ = manager.driver_module.ContainerDriver
        self.driver.pulls_own_images = True
        self.driver.check_container_exist.return_value = False
        self.driver.create.side_effect = lambda c, one, *a, **k: one
        self.driver.start.side_effect = self._started
        for name in ('zun.common.utils.spawn_n',):
            patch = mock.patch(name,
                               side_effect=lambda f, *a, **k: f(*a, **k))
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch('zun.compute.notifications.notify')
        self.notify = patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(self.manager, '_get_network_info',
                                  return_value=[{'network': 'n',
                                                 'port': 'p'}])
        patch.start()
        self.addCleanup(patch.stop)

        self.uuid = uuidutils.generate_uuid()
        utils.create_test_container(
            context=self.context, uuid=self.uuid, name='one',
            host=self.here, container_id=None, status=consts.REBUILDING,
            container_type=consts.TYPE_CONTAINER)
        with sqlalchemy_api._session_for_write() as session:
            session.add(models.ContainerMove(
                uuid=uuidutils.generate_uuid(), resource_uuid=self.uuid,
                resource_type='container', source_host=OFF,
                dest_host=self.here, source_container_id='old',
                status='rebuilding', under_way=self.uuid))
        self.move = dbapi.move_under_way(self.context, self.uuid)

    @staticmethod
    def _started(context, container):
        container.status = consts.RUNNING
        container.container_id = 'new-id'
        return container

    def _container(self):
        return objects.Container.get_by_uuid(self.context, self.uuid)

    def _move(self):
        return dbapi.get_move(self.context, self.move['uuid'])

    def _told(self):
        self.manager.container_move(self.context, self._container(),
                                    self.move['uuid'])

    def _volume(self):
        volume = utils.create_test_volume(
            context=self.context, uuid=uuidutils.generate_uuid(),
            cinder_volume_id=uuidutils.generate_uuid(), host=None,
            volume_provider='cinder', connection_info=None)
        utils.create_test_volume_mapping(
            context=self.context, uuid=uuidutils.generate_uuid(),
            container_uuid=self.uuid, volume_id=volume['id'])

    def test_it_is_made_with_its_ports_and_volumes_and_started(self):
        self._volume()

        self._told()

        self.driver.attach_volume.assert_called_once()
        networks = self.driver.create.call_args[0][3]
        self.assertEqual('p', networks[0]['port'])
        volumes = self.driver.create.call_args[0][4]
        self.assertEqual(1, len(volumes[self.uuid]))
        container = self._container()
        self.assertEqual((consts.RUNNING, 'new-id'),
                         (container.status, container.container_id))
        self.assertIsNotNone(container.started_at)
        self.assertEqual('done', self._move()['status'])

    def test_a_try_that_failed_ends_nothing_and_is_tried_again(self):
        # Not as a create that fails: that ends the container as an
        # error and removes the volumes made for it.
        self._volume()
        self.driver.create.side_effect = RuntimeError('not now')

        self._told()

        self.assertEqual(consts.REBUILDING, self._container().status)
        self.assertEqual('rebuilding', self._move()['status'])
        self.assertIsNotNone(self._move()['detail'])
        self.driver.delete_volume.assert_not_called()
        self.driver.detach_volume.assert_not_called()
        self.assertEqual(1, len(objects.VolumeMapping.list_by_container(
            self.context, self.uuid)))

        self.driver.create.side_effect = lambda c, one, *a, **k: one
        self._told()
        self.assertEqual('done', self._move()['status'])

    def test_what_an_earlier_try_left_is_removed_and_its_ports_kept(self):
        container = self._container()
        container.addresses = {'n': [{'port': 'p', 'addr': '10.0.0.5',
                                      'preserve_on_delete': False}]}
        container.save(self.context)
        self.driver.check_container_exist.return_value = True

        self._told()

        removed = self.driver.delete.call_args[0][1]
        self.assertTrue(removed.addresses['n'][0]['preserve_on_delete'])
        # Only for that removal: deleted later, its ports go with it.
        self.assertFalse(
            self._container().addresses['n'][0]['preserve_on_delete'])

    def test_one_that_cannot_be_made_is_written_off(self):
        self.driver.create.side_effect = exception.ImageNotFound(
            image='gone')

        self._told()

        move = self._move()
        self.assertEqual(('error', 'move.cannot-be-made'),
                         (move['status'], move['reason']))
        self.assertEqual(consts.ERROR, self._container().status)

    def test_given_up_it_is_unmade_and_written_off(self):
        dbapi.update_move(self.context, self.move['uuid'],
                          {'status': 'abandoning'})

        self.manager.container_move_abandon(
            self.context, self._container(), self.move['uuid'])

        self.assertEqual('abandoned', self._move()['status'])
        container = self._container()
        self.assertEqual((consts.ERROR, reasons.NOT_MOVED),
                         (container.status, container.status_reason))

    def test_found_at_start_it_is_gone_on_with(self):
        self.manager._resume_container_moves(self.context)

        self.assertEqual('done', self._move()['status'])
