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

"""A capsule whose host lost power is made again on another.

What the API does of it: it is taken from the host, what that host held
in Cinder is let go before anyone else attaches it, another host is
chosen, and that host is told. Every step can be done twice, since the
one who asked asks again; and no two do it at once.
"""

import datetime
from unittest import mock

from oslo_utils import timeutils
from oslo_utils import uuidutils

from zun.common import consts
from zun.common import exception
from zun.compute import move as move_module
from zun.compute import reasons
from zun.db import api as dbapi
from zun.db.sqlalchemy import api as sqlalchemy_api
from zun.db.sqlalchemy import models
from zun import objects
from zun.tests.unit.db import base
from zun.tests.unit.db import utils

OFF = 'node-1'
OTHER = 'node-2'


class _Base(base.DbTestCase):

    runtime = 'kata'

    def setUp(self):
        super().setUp()
        for number, host in enumerate((OFF, OTHER)):
            utils.create_test_zun_service(host=host, binary='zun-compute',
                                          availability_zone='az1')
            utils.create_test_compute_node(
                context=self.context, uuid=uuidutils.generate_uuid(),
                rp_uuid=uuidutils.generate_uuid(), hostname=host,
                capsule_runtimes=['runc', 'kata'])
        self.uuid = uuidutils.generate_uuid()
        row = utils.create_test_container(
            context=self.context, uuid=self.uuid, name='cap', host=OFF,
            container_id='old-sandbox', status=consts.RUNNING,
            runtime=self.runtime, container_type=consts.TYPE_CAPSULE)
        self.member = utils.create_test_container(
            context=self.context, uuid=uuidutils.generate_uuid(), name='m',
            host=OFF, status=consts.RUNNING, capsule_id=row['id'],
            container_type=consts.TYPE_CAPSULE_CONTAINER)

        self.api = mock.Mock()
        self.api._schedule_container.return_value = {'host': OTHER,
                                                     'limits': {}}
        self.placement = self.api.scheduler_client.placement_client
        self.mover = move_module.Mover(self.api)
        patch = mock.patch.object(move_module.cinder_workflow,
                                  'CinderWorkflow')
        self.cinder = patch.start().return_value
        self.addCleanup(patch.stop)
        patch = mock.patch.object(move_module.notifications, 'notify')
        self.notify = patch.start()
        self.addCleanup(patch.stop)

    def _off(self, ago=121):
        dbapi.update_zun_service(OFF, 'zun-compute', {'forced_down': True})
        with sqlalchemy_api._session_for_write() as session:
            session.query(models.ZunService).filter_by(host=OFF).update(
                {'fenced_at': timeutils.utcnow() -
                 datetime.timedelta(seconds=ago)})

    def _capsule(self):
        return objects.Capsule.get_by_uuid(self.context, self.uuid)

    def _volume(self, **kwargs):
        volume = utils.create_test_volume(
            context=self.context, uuid=uuidutils.generate_uuid(),
            cinder_volume_id=uuidutils.generate_uuid(), host=OFF,
            volume_provider='cinder', **kwargs)
        utils.create_test_volume_mapping(
            context=self.context, uuid=uuidutils.generate_uuid(),
            container_uuid=self.member['uuid'], volume_id=volume['id'])
        return volume

    def _left_idle(self, move):
        with sqlalchemy_api._session_for_write() as session:
            session.query(models.ContainerMove).filter_by(
                uuid=move['uuid']).update(
                    {'updated_at': timeutils.utcnow() -
                     datetime.timedelta(seconds=move_module.MOVE_IDLE + 5)})


class TestACapsuleIsMoved(_Base):

    def test_from_a_host_that_is_off_to_another(self):
        self._off()

        move = self.mover.take(self.context, self._capsule())

        self.assertEqual('rebuilding', move['status'])
        self.assertEqual(OFF, move['source_host'])
        self.assertEqual(OTHER, move['dest_host'])
        capsule = self._capsule()
        self.assertEqual(OTHER, capsule.host)
        self.assertEqual(consts.REBUILDING, capsule.status)
        self.assertIsNone(capsule.container_id)
        self.api.rpcapi.capsule_move.assert_called_once_with(
            self.context, mock.ANY, move['uuid'])
        self.assertEqual(
            OTHER, self.api.rpcapi.capsule_move.call_args[0][1].host)

    def test_the_host_it_was_on_is_never_chosen_and_one_like_it_is(self):
        self._off()

        self.mover.take(self.context, self._capsule())

        spec = self.api._schedule_container.call_args[0][2]
        self.assertEqual([OFF], spec['ignore_hosts'])
        self.assertEqual('az1', spec['availability_zone'])
        self.assertNotIn('requested_host', spec)

    def test_to_the_host_it_was_asked_to(self):
        self._off()

        self.mover.take(self.context, self._capsule(), host=OTHER)

        spec = self.api._schedule_container.call_args[0][2]
        self.assertEqual(OTHER, spec['requested_host'])

    def test_what_the_old_host_held_is_let_go_before_another_is_chosen(self):
        self._off()
        order = mock.Mock()
        order.attach_mock(self.placement.delete_allocation_for_container,
                          'unclaim')
        order.attach_mock(self.api._schedule_container, 'schedule')
        order.attach_mock(self.cinder.release_from_a_host_that_is_off,
                          'release')
        self._volume(connection_info='{"data": {}}')

        self.mover.take(self.context, self._capsule())

        self.assertEqual(['release', 'unclaim', 'schedule'],
                         [call[0] for call in order.mock_calls
                          if '.' not in call[0]])
        self.placement.delete_allocation_for_container.assert_called_with(
            self.context, self.uuid)
        mapping = objects.VolumeMapping.list_by_container(
            self.context, self.member['uuid'])[0]
        self.assertIsNone(mapping.connection_info)
        self.assertIsNone(mapping.host)

    def test_a_volume_that_is_not_let_go_stops_it_there(self):
        self._off()
        self._volume(connection_info='{"data": {}}')
        self.cinder.release_from_a_host_that_is_off.side_effect = \
            RuntimeError('cinder is away')

        move = self.mover.take(self.context, self._capsule())

        self.assertEqual('releasing', move['status'])
        self.assertIn('cinder is away', move['detail'])
        self.api._schedule_container.assert_not_called()
        self.api.rpcapi.capsule_move.assert_not_called()
        mapping = objects.VolumeMapping.list_by_container(
            self.context, self.member['uuid'])[0]
        self.assertIsNotNone(mapping.connection_info)

    def test_asked_again_it_is_taken_on_from_where_it_was_left(self):
        self._off()
        self._volume(connection_info='{"data": {}}')
        self.cinder.release_from_a_host_that_is_off.side_effect = \
            RuntimeError('cinder is away')
        first = self.mover.take(self.context, self._capsule())
        self.cinder.release_from_a_host_that_is_off.side_effect = None
        self._left_idle(first)

        again = self.mover.take(self.context, self._capsule())

        self.assertEqual(first['uuid'], again['uuid'])
        self.assertEqual('rebuilding', again['status'])
        self.assertIsNone(again['detail'])

    def test_asked_again_while_someone_is_at_it_nothing_is_done_twice(self):
        self._off()
        self._volume(connection_info='{"data": {}}')
        self.cinder.release_from_a_host_that_is_off.side_effect = \
            RuntimeError('cinder is away')
        first = self.mover.take(self.context, self._capsule())
        self.cinder.release_from_a_host_that_is_off.reset_mock(
            side_effect=True)

        again = self.mover.take(self.context, self._capsule())

        self.assertEqual(first['uuid'], again['uuid'])
        self.assertEqual('releasing', again['status'])
        self.cinder.release_from_a_host_that_is_off.assert_not_called()

    def test_with_no_room_anywhere_it_waits(self):
        self._off()
        self.api._schedule_container.side_effect = exception.NoValidHost(
            reason='')

        move = self.mover.take(self.context, self._capsule())

        self.assertEqual('scheduling', move['status'])
        self.assertIsNone(move['dest_host'])
        self.assertEqual('waiting', move_module.status_for_owner(move))
        self.assertEqual(OFF, self._capsule().host)
        self.api.rpcapi.capsule_move.assert_not_called()

    def test_asked_again_once_it_has_a_host_that_host_is_told_again(self):
        self._off()
        first = self.mover.take(self.context, self._capsule())
        self.placement.delete_allocation_for_container.reset_mock()

        self.mover.take(self.context, self._capsule())

        self.assertEqual(2, self.api.rpcapi.capsule_move.call_count)
        self.assertEqual(
            first['uuid'], self.api.rpcapi.capsule_move.call_args[0][2])
        # What the new host holds for it is not given back.
        self.placement.delete_allocation_for_container.assert_not_called()


class TestWhatIsNotMoved(_Base):

    def _refused(self, error):
        refused = self.assertRaises(error, self.mover.take, self.context,
                                    self._capsule())
        self.assertEqual([], dbapi.list_moves(self.context))
        self.assertEqual('old-sandbox', self._capsule().container_id)
        return refused

    def test_from_a_host_not_known_to_be_off(self):
        self.assertEqual('move.host-not-fenced', self._refused(
            exception.MoveHostNotFenced).error_code)

    def test_from_a_host_off_for_too_short(self):
        self._off(ago=20)
        refused = self._refused(exception.MoveFencedTooRecent)
        self.assertTrue(98 <= refused.retry_after <= 101)

    def test_one_being_deleted(self):
        self._off()
        dbapi.update_container(self.context, consts.TYPE_CAPSULE, self.uuid,
                               {'task_state': consts.CONTAINER_DELETING})
        self.assertEqual('move.being-deleted', self._refused(
            exception.MoveOfBeingDeleted).error_code)

    def test_one_that_ran_to_its_end(self):
        self._off()
        dbapi.update_container(self.context, consts.TYPE_CAPSULE, self.uuid,
                               {'status': consts.STOPPED})
        dbapi.update_container(
            self.context, consts.TYPE_CAPSULE_CONTAINER, self.member['uuid'],
            {'status': consts.STOPPED, 'status_detail': 'exit:0',
             'exit_code': 0, 'restart_policy': {'Name': 'no'}})
        self.assertEqual('move.finished', self._refused(
            exception.MoveOfFinished).error_code)

    def test_one_that_stopped_and_will_start_again_is_moved(self):
        self._off()
        dbapi.update_container(self.context, consts.TYPE_CAPSULE, self.uuid,
                               {'status': consts.STOPPED})
        dbapi.update_container(
            self.context, consts.TYPE_CAPSULE_CONTAINER, self.member['uuid'],
            {'status': consts.STOPPED, 'status_detail': 'exit:1',
             'exit_code': 1, 'restart_policy': {'Name': 'always'}})

        move = self.mover.take(self.context, self._capsule())

        self.assertEqual('rebuilding', move['status'])

    def test_one_that_failed_is_not_run_again(self):
        self._off()
        dbapi.update_container(self.context, consts.TYPE_CAPSULE, self.uuid,
                               {'status': consts.ERROR})
        self.assertEqual('move.finished', self._refused(
            exception.MoveOfFinished).error_code)

    def test_one_no_other_host_has_the_runtime_for(self):
        self._off()
        dbapi.update_container(self.context, consts.TYPE_CAPSULE, self.uuid,
                               {'runtime': 'gvisor'})
        self.assertEqual('move.no-compatible-host', self._refused(
            exception.MoveNoCompatibleHost).error_code)

    def test_the_first_reason_that_holds_is_the_one_given(self):
        # Being deleted, and on a host that is not off: the host is said.
        dbapi.update_container(self.context, consts.TYPE_CAPSULE, self.uuid,
                               {'task_state': consts.CONTAINER_DELETING})
        self._refused(exception.MoveHostNotFenced)


class TestOneThatWasBeingCreated(_Base):

    def _creating(self, **member):
        dbapi.update_container(
            self.context, consts.TYPE_CAPSULE, self.uuid,
            {'status': consts.CREATING,
             'task_state': consts.CONTAINER_CREATING})
        if member:
            dbapi.update_container(
                self.context, consts.TYPE_CAPSULE_CONTAINER,
                self.member['uuid'], member)

    def test_it_is_not_made_elsewhere_and_ends_as_what_never_started(self):
        self._off()
        self._creating(started_at=None)
        self._volume(connection_info='{"data": {}}')

        move = self.mover.take(self.context, self._capsule())

        self.assertEqual('abandoned', move['status'])
        self.assertEqual('move.was-being-created', move['reason'])
        capsule = self._capsule()
        self.assertEqual(consts.ERROR, capsule.status)
        self.assertEqual(reasons.SANDBOX_NOT_STARTED, capsule.status_reason)
        self.assertIsNone(capsule.container_id)
        self.api._schedule_container.assert_not_called()
        self.api.rpcapi.capsule_move.assert_not_called()
        # What it held is let go before it says it holds nothing.
        self.cinder.release_from_a_host_that_is_off.assert_called_once()
        self.placement.delete_allocation_for_container.assert_called_once()
        # And the host still has it to clean.
        self.assertEqual({OFF: 1},
                         dbapi.moves_to_clean(self.context, [OFF]))

    def test_one_of_whose_members_ran_is_not_said_never_to_have(self):
        self._off()
        self._creating(started_at=timeutils.utcnow())

        self.mover.take(self.context, self._capsule())

        self.assertEqual(reasons.NOT_MOVED, self._capsule().status_reason)

    def test_asked_again_it_is_one_that_ended(self):
        self._off()
        self._creating(started_at=None)
        self.mover.take(self.context, self._capsule())

        self.assertRaises(exception.MoveOfFinished, self.mover.take,
                          self.context, self._capsule())
        self.assertEqual(1, len(dbapi.list_moves(self.context)))


class TestAMoveIsGivenUp(_Base):

    def test_before_another_host_had_it(self):
        self._off()
        self.api._schedule_container.side_effect = exception.NoValidHost(
            reason='')
        self._volume(connection_info='{"data": {}}')
        self.mover.take(self.context, self._capsule())
        self.cinder.release_from_a_host_that_is_off.reset_mock()

        move = self.mover.give_up(self.context, self._capsule())

        self.assertEqual('abandoned', move['status'])
        self.assertIsNotNone(move['finished_at'])
        capsule = self._capsule()
        self.assertEqual(consts.ERROR, capsule.status)
        self.assertEqual(reasons.NOT_MOVED, capsule.status_reason)
        self.assertIsNone(dbapi.move_under_way(self.context, self.uuid))
        self.api.rpcapi.capsule_move_abandon.assert_not_called()

    def test_once_another_host_has_it_that_host_unmakes_it(self):
        self._off()
        self.mover.take(self.context, self._capsule())

        move = self.mover.give_up(self.context, self._capsule())

        # Not written off here: only that host knows its volumes let go.
        self.assertEqual('abandoning', move['status'])
        self.assertEqual(consts.REBUILDING, self._capsule().status)
        self.api.rpcapi.capsule_move_abandon.assert_called_once_with(
            self.context, mock.ANY, move['uuid'])

    def test_given_up_while_a_host_was_chosen_the_claim_is_given_back(self):
        self._off()

        def choose(*args):
            # Whoever asked gave it up before the scheduler answered.
            self.mover.give_up(self.context, self._capsule())
            self.placement.delete_allocation_for_container.reset_mock()
            return {'host': OTHER, 'limits': {}}
        self.api._schedule_container.side_effect = choose

        move = self.mover.take(self.context, self._capsule())

        self.assertEqual('abandoned', move['status'])
        self.placement.delete_allocation_for_container. \
            assert_called_once_with(self.context, self.uuid)
        self.api.rpcapi.capsule_move.assert_not_called()
        self.assertEqual(OFF, self._capsule().host)

    def test_given_up_as_it_was_handed_over_the_new_host_winds_it_up(self):
        self._off()
        self.mover.take(self.context, self._capsule())
        # The move names the new host; the capsule's record not yet.
        dbapi.update_container(self.context, consts.TYPE_CAPSULE, self.uuid,
                               {'host': OFF})

        move = self.mover.give_up(self.context, self._capsule())

        self.assertEqual('abandoning', move['status'])
        self.assertEqual(OTHER, self._capsule().host)
        self.assertEqual(consts.REBUILDING, self._capsule().status)
        self.api.rpcapi.capsule_move_abandon.assert_called_once()

    def test_handed_over_after_it_was_given_up_nobody_is_told_to_make(self):
        self._off()
        move = self.mover.take(self.context, self._capsule())
        self.api.rpcapi.capsule_move.reset_mock()
        dbapi.update_move(self.context, move['uuid'],
                          {'status': 'abandoning'})

        self.mover._hand_over(self.context, self.uuid, move)

        self.api.rpcapi.capsule_move.assert_not_called()

    def test_given_up_it_is_not_gone_on_with(self):
        self._off()
        self.mover.take(self.context, self._capsule())
        self.mover.give_up(self.context, self._capsule())
        self.api.rpcapi.capsule_move.reset_mock()

        move = self.mover.take(self.context, self._capsule())

        self.assertEqual('abandoning', move['status'])
        self.api.rpcapi.capsule_move.assert_not_called()

    def test_given_up_twice_is_given_up(self):
        self._off()
        self.api._schedule_container.side_effect = exception.NoValidHost(
            reason='')
        self.mover.take(self.context, self._capsule())
        first = self.mover.give_up(self.context, self._capsule())

        again = self.mover.give_up(self.context, self._capsule())

        self.assertEqual(first['uuid'], again['uuid'])
        self.assertEqual('abandoned', again['status'])

    def test_what_was_never_moved_has_nothing_to_give_up(self):
        self.assertRaises(exception.MoveNotFound, self.mover.give_up,
                          self.context, self._capsule())

    def test_what_has_been_moved_is_not_taken_back(self):
        self._off()
        move = self.mover.take(self.context, self._capsule())
        dbapi.update_move(self.context, move['uuid'], {'status': 'done'})

        self.assertRaises(exception.Conflict, self.mover.give_up,
                          self.context, self._capsule())
        self.assertEqual(OTHER, self._capsule().host)


class TestOneOnAHostThatIsOffIsDeleted(_Base):
    """Its host will not do it: a host that is up does."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(move_module.Mover, '_a_host_that_is_up',
                                  return_value=OTHER)
        self.live = patch.start()
        self.addCleanup(patch.stop)

    def test_let_go_of_and_given_to_a_host_that_is_up(self):
        self._off()
        self._volume(connection_info='{"data": {}}')

        self.assertTrue(self.mover.delete(self.context, self._capsule()))

        capsule = self._capsule()
        self.assertEqual(OTHER, capsule.host)
        self.assertIsNone(capsule.container_id)
        self.assertEqual(consts.CONTAINER_DELETING, capsule.task_state)
        self.cinder.release_from_a_host_that_is_off.assert_called_once()
        told = self.api.rpcapi.container_delete.call_args[0][1]
        self.assertEqual(OTHER, told.host)
        # Taken from its host, which removes what it has of it once back.
        self.assertEqual({self.uuid}, dbapi.taken_from(self.context, OFF))
        move = dbapi.move_under_way(self.context, self.uuid)
        self.assertEqual(('abandoning', 'move.deleted'),
                         (move['status'], move['reason']))

    def test_not_while_its_host_is_only_not_heard_from(self):
        self.assertFalse(self.mover.delete(self.context, self._capsule()))

        self.assertEqual(OFF, self._capsule().host)
        self.api.rpcapi.container_delete.assert_not_called()
        self.assertIsNone(dbapi.move_under_way(self.context, self.uuid))

    def test_not_before_its_host_was_silent_for_long_enough(self):
        self._off(ago=30)

        self.assertFalse(self.mover.delete(self.context, self._capsule()))

        self.api.rpcapi.container_delete.assert_not_called()

    def test_not_while_a_volume_is_not_let_go(self):
        self._off()
        self._volume(connection_info='{"data": {}}')
        self.cinder.release_from_a_host_that_is_off.side_effect = \
            RuntimeError('cinder is away')

        self.assertFalse(self.mover.delete(self.context, self._capsule()))

        self.assertEqual(OFF, self._capsule().host)
        self.api.rpcapi.container_delete.assert_not_called()
        # Asked again at once, it is said to be under way, which it is
        # for whoever takes it on next.
        self.assertTrue(self.mover.delete(self.context, self._capsule()))
        self.api.rpcapi.container_delete.assert_not_called()

    def test_one_waiting_for_a_host_to_move_to_is_deleted_instead(self):
        self._off()
        self.api._schedule_container.return_value = None
        self.mover.take(self.context, self._capsule())

        self.assertTrue(self.mover.delete(self.context, self._capsule()))

        self.assertEqual(OTHER, self._capsule().host)

    def test_not_one_another_host_is_making(self):
        self._off()
        self.mover.take(self.context, self._capsule())
        self.api.rpcapi.container_delete.reset_mock()

        self.assertFalse(self.mover.delete(self.context, self._capsule()))

        self.api.rpcapi.container_delete.assert_not_called()

    def test_one_written_off_after_a_move_is_deleted_too(self):
        self._off()
        self.api._schedule_container.return_value = None
        self.mover.take(self.context, self._capsule())
        self.mover.give_up(self.context, self._capsule())
        self.assertEqual(consts.ERROR, self._capsule().status)

        self.assertTrue(self.mover.delete(self.context, self._capsule()))

        self.assertEqual(OTHER, self._capsule().host)

    def test_not_when_no_host_is_up(self):
        self._off()
        self.live.return_value = None

        self.assertFalse(self.mover.delete(self.context, self._capsule()))

        self.assertEqual(OFF, self._capsule().host)

    def test_asked_twice_at_once_it_is_given_to_one_host(self):
        self._off()
        self.assertTrue(self.mover.delete(self.context, self._capsule()))
        dbapi.update_container(self.context, consts.TYPE_CAPSULE, self.uuid,
                               {'host': OFF})

        # The answer is that it is being deleted; nobody is told again.
        self.assertTrue(self.mover.delete(self.context, self._capsule()))

        self.api.rpcapi.container_delete.assert_called_once()

    def test_left_where_it_was_it_is_taken_on_again(self):
        self._off()
        self._volume(connection_info='{"data": {}}')
        self.cinder.release_from_a_host_that_is_off.side_effect = \
            RuntimeError('cinder is away')
        self.assertFalse(self.mover.delete(self.context, self._capsule()))
        self.cinder.release_from_a_host_that_is_off.side_effect = None
        self._left_idle(dbapi.move_under_way(self.context, self.uuid))

        self.assertTrue(self.mover.delete(self.context, self._capsule()))

        self.api.rpcapi.container_delete.assert_called_once()

    def test_the_wish_left_with_a_host_now_off_is_carried_out(self):
        dbapi.update_container(
            self.context, consts.TYPE_CAPSULE, self.uuid,
            {'task_state': consts.CONTAINER_DELETING})
        self.assertEqual(0, self.mover.delete_what_was_to_be(self.context))
        self._off()

        self.assertEqual(1, self.mover.delete_what_was_to_be(self.context))

        self.assertEqual(OTHER, self._capsule().host)
        self.api.rpcapi.container_delete.assert_called_once()

    def test_one_nobody_asked_to_delete_is_left_on_its_host(self):
        self._off()

        self.assertEqual(0, self.mover.delete_what_was_to_be(self.context))

        self.assertEqual(OFF, self._capsule().host)
        self.assertIsNone(dbapi.move_under_way(self.context, self.uuid))


class TestAContainerOnAHostThatIsOffIsDeleted(_Base):
    """A container of its own is deleted the same way."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(move_module.Mover, '_a_host_that_is_up',
                                  return_value=OTHER)
        patch.start()
        self.addCleanup(patch.stop)
        self.one = uuidutils.generate_uuid()
        utils.create_test_container(
            context=self.context, uuid=self.one, name='one', host=OFF,
            container_id='old-id', status=consts.RUNNING,
            container_type=consts.TYPE_CONTAINER)

    def _container(self):
        return objects.Container.get_by_uuid(self.context, self.one)

    def _volume_of_it(self):
        volume = utils.create_test_volume(
            context=self.context, uuid=uuidutils.generate_uuid(),
            cinder_volume_id=uuidutils.generate_uuid(), host=OFF,
            volume_provider='cinder', connection_info='{"data": {}}')
        utils.create_test_volume_mapping(
            context=self.context, uuid=uuidutils.generate_uuid(),
            container_uuid=self.one, volume_id=volume['id'])

    def test_its_volumes_are_let_go_and_a_host_that_is_up_deletes_it(self):
        self._off()
        self._volume_of_it()

        self.assertTrue(self.mover.delete(self.context, self._container()))

        container = self._container()
        self.assertEqual(OTHER, container.host)
        self.assertIsNone(container.container_id)
        self.cinder.release_from_a_host_that_is_off.assert_called_once()
        args = self.api.rpcapi.container_delete.call_args[0]
        self.assertIsInstance(args[1], objects.Container)
        # Forced: whatever state its record was left in.
        self.assertIs(True, args[2])
        self.assertEqual({self.one}, dbapi.taken_from(self.context, OFF))

    def test_not_while_its_host_is_only_not_heard_from(self):
        self.assertFalse(self.mover.delete(self.context, self._container()))

        self.assertEqual(OFF, self._container().host)
        self.assertEqual('old-id', self._container().container_id)


class TestAContainerIsMoved(_Base):
    """A container of its own is moved as a capsule is, to a host that
    makes containers with the same program.
    """

    CRI = 'node-3'

    def setUp(self):
        super().setUp()
        utils.create_test_zun_service(host=self.CRI, binary='zun-compute',
                                      availability_zone='az1')
        utils.create_test_compute_node(
            context=self.context, uuid=uuidutils.generate_uuid(),
            rp_uuid=uuidutils.generate_uuid(), hostname=self.CRI,
            container_driver='cri')
        self.one = uuidutils.generate_uuid()
        self._make(consts.RUNNING)

    def _make(self, status):
        self.one = uuidutils.generate_uuid()
        utils.create_test_container(
            context=self.context, uuid=self.one, name='c-' + self.one[:6],
            host=OFF, container_id='old-id', status=status,
            container_type=consts.TYPE_CONTAINER)

    def _container(self):
        return objects.Container.get_by_uuid(self.context, self.one)

    def test_one_that_ran_is_made_by_a_host_of_the_same_kind(self):
        self._off()

        move = self.mover.take(self.context, self._container())

        self.assertEqual('rebuilding', move['status'])
        self.assertEqual('container', move['resource_type'])
        self.assertEqual(OTHER, move['dest_host'])
        container = self._container()
        self.assertEqual((OTHER, consts.REBUILDING, None),
                         (container.host, container.status,
                          container.container_id))
        told = self.api.rpcapi.container_move.call_args[0]
        self.assertIsInstance(told[1], objects.Container)
        self.assertEqual(move['uuid'], told[2])
        self.api.rpcapi.capsule_move.assert_not_called()
        spec = self.api._schedule_container.call_args[0][2]
        self.assertEqual({OFF, self.CRI}, set(spec['ignore_hosts']))

    def test_one_that_did_not_run_stays_where_it_is(self):
        self._off()
        for status in (consts.STOPPED, consts.CREATED, consts.ERROR):
            self._make(status)
            self.assertRaises(exception.MoveOfFinished, self.mover.take,
                              self.context, self._container())
            self.assertEqual(OFF, self._container().host)

    def test_not_when_no_other_host_is_of_its_kind(self):
        self._off()
        with sqlalchemy_api._session_for_write() as session:
            session.query(models.ComputeNode).filter_by(
                hostname=OTHER).update({'container_driver': 'cri'})

        self.assertRaises(exception.MoveNoCompatibleHost, self.mover.take,
                          self.context, self._container())

    def test_one_being_created_is_written_off(self):
        self._off()
        self._make(consts.CREATING)

        move = self.mover.take(self.context, self._container())

        self.assertEqual(('abandoned', 'move.was-being-created'),
                         (move['status'], move['reason']))
        container = self._container()
        self.assertEqual((consts.ERROR, reasons.NOT_MOVED),
                         (container.status, container.status_reason))

    def test_given_up_once_a_host_has_it_that_host_is_told(self):
        self._off()
        self.mover.take(self.context, self._container())

        move = self.mover.give_up(self.context, self._container())

        self.assertEqual('abandoning', move['status'])
        told = self.api.rpcapi.container_move_abandon.call_args[0]
        self.assertIsInstance(told[1], objects.Container)
        self.api.rpcapi.capsule_move_abandon.assert_not_called()

    def test_given_up_before_a_host_has_it(self):
        self._off()
        self.api._schedule_container.side_effect = exception.NoValidHost(
            reason='none')
        self.mover.take(self.context, self._container())

        move = self.mover.give_up(self.context, self._container())

        self.assertEqual('abandoned', move['status'])
        self.assertEqual(consts.ERROR, self._container().status)
