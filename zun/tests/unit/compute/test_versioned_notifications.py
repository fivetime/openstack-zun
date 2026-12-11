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

"""The versioned notifications: what is sent, where, and in what shape."""

import datetime
from unittest import mock

from zun.common import consts
from zun.common import rpc
from zun.compute import notifications
from zun.compute import reasons
from zun import objects
from zun.tests.unit.db import base
from zun.tests.unit.db import utils

UUID = 'ea8e2a25-2901-438d-8157-de7ffd68d051'


def _data(call):
    """The payload's data and its name, from a call to the notifier."""
    primitive = call[0][2]
    return primitive['zun_object.name'], primitive['zun_object.data']


class TestNotifierPerFormat(base.DbTestCase):
    """[notifications] notification_format picks the notifiers, as in nova."""

    def setUp(self):
        super(TestNotifierPerFormat, self).setUp()
        saved = (rpc.NOTIFIER, rpc.VERSIONED_NOTIFIER,
                 rpc.NOTIFICATION_TRANSPORT, rpc.TRANSPORT)
        self.addCleanup(self._restore, saved)
        for name in ('get_rpc_transport', 'get_notification_transport'):
            patcher = mock.patch.object(rpc.messaging, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(rpc.messaging, 'Notifier')
        self.notifier = patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _restore(saved):
        (rpc.NOTIFIER, rpc.VERSIONED_NOTIFIER,
         rpc.NOTIFICATION_TRANSPORT, rpc.TRANSPORT) = saved

    def _init(self, fmt):
        self.config(notification_format=fmt, group='notifications')
        rpc.init(rpc.CONF)
        return [c[1] for c in self.notifier.call_args_list]

    def test_unversioned_is_the_default_and_sends_no_versioned(self):
        legacy, versioned = self._init('unversioned')

        self.assertNotIn('driver', legacy)
        self.assertEqual('noop', versioned['driver'])

    def test_both_sends_versioned_on_its_own_topic(self):
        legacy, versioned = self._init('both')

        self.assertNotIn('driver', legacy)
        self.assertNotIn('driver', versioned)
        self.assertEqual(['versioned_notifications'], versioned['topics'])

    def test_versioned_alone_silences_the_unversioned(self):
        legacy, versioned = self._init('versioned')

        self.assertEqual('noop', legacy['driver'])
        self.assertNotIn('driver', versioned)

    def test_the_publisher_is_the_binary_and_host_as_in_nova(self):
        self._init('both')
        self.notifier.return_value.is_enabled.return_value = True
        self.addCleanup(setattr, rpc, 'BINARY', rpc.BINARY)
        rpc.BINARY = 'zun-compute'

        rpc.get_versioned_notifier(host='node-1')

        self.notifier.return_value.prepare.assert_called_with(
            publisher_id='zun-compute:node-1')


class VersionedTestCase(base.DbTestCase):

    def setUp(self):
        super(VersionedTestCase, self).setUp()
        patcher = mock.patch.object(rpc, 'get_versioned_notifier')
        self.versioned = patcher.start().return_value
        self.addCleanup(patcher.stop)
        # The unversioned notifications are not what is tested here.
        patcher = mock.patch.object(rpc, 'get_notifier', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _container(self, **kwargs):
        record = utils.get_test_container(**kwargs)
        record.pop('capsule_id', None)
        record.pop('cpuset', None)
        container = objects.Container(self.context)
        for field in ('uuid', 'container_id', 'name', 'project_id',
                      'user_id', 'image', 'cpu', 'memory', 'disk', 'status',
                      'status_reason', 'task_state', 'host', 'labels',
                      'addresses', 'restart_policy', 'runtime', 'exit_code',
                      'created_at', 'started_at', 'updated_at'):
            setattr(container, field, record.get(field))
        container.obj_reset_changes()
        return container


class TestAction(VersionedTestCase):

    def test_a_phase_is_an_action_payload_on_the_info_topic(self):
        notifications.notify(self.context, self._container(), 'create',
                             'end')

        call = self.versioned.info.call_args
        self.assertEqual('container.create.end', call[0][1])
        name, data = _data(call)
        self.assertEqual('ContainerActionPayload', name)
        self.assertEqual('zun', call[0][2]['zun_object.namespace'])
        self.assertEqual('1.1', call[0][2]['zun_object.version'])
        self.assertIsNone(data['fault'])

    def test_it_carries_nova_field_names(self):
        notifications.notify(self.context, self._container(), 'start', 'end')

        _name, data = _data(self.versioned.info.call_args)
        self.assertEqual(UUID, data['uuid'])
        self.assertEqual('container1', data['display_name'])
        self.assertEqual('fake_project', data['tenant_id'])
        self.assertEqual('running', data['state'])
        self.assertEqual('running', data['power_state'])
        self.assertIsNone(data['task_state'])

    def test_ip_addresses_are_shaped_like_nova(self):
        notifications.notify(self.context, self._container(), 'start', 'end')

        _name, data = _data(self.versioned.info.call_args)
        ips = [ip['zun_object.data'] for ip in data['ip_addresses']]
        self.assertEqual(
            [('private', '172.24.4.4', 4,
              '22626847-f511-42ee-ab06-8a9764ad2680'),
             ('private', '2001:db8::5', 6,
              '22626847-f511-42ee-ab06-8a9764ad2680')],
            [(ip['label'], ip['address'], ip['version'], ip['port_uuid'])
             for ip in ips])

    def test_an_error_goes_to_the_error_priority_with_a_fault(self):
        notifications.notify_error(
            self.context, self._container(), 'stop',
            RuntimeError('/var/lib/containerd/x: no such file'))

        call = self.versioned.error.call_args
        self.assertEqual('container.stop.error', call[0][1])
        _name, data = _data(call)
        fault = data['fault']['zun_object.data']
        self.assertEqual('RuntimeError', fault['exception'])

    def test_a_fault_never_carries_the_exception_text(self):
        """It is read outside the control plane: paths, hosts, commands."""
        notifications.notify_error(
            self.context, self._container(), 'stop',
            RuntimeError('/var/lib/containerd/x: no such file'))

        _name, data = _data(self.versioned.error.call_args)
        message = data['fault']['zun_object.data']['exception_message']
        self.assertNotIn('containerd', message)
        self.assertEqual('The container could not be stopped', message)

    def test_a_fault_keeps_a_sentence_written_for_the_tenant(self):
        notifications.notify_error(
            self.context, self._container(), 'create',
            RuntimeError('failed to pull image: manifest unknown'))

        _name, data = _data(self.versioned.error.call_args)
        self.assertEqual(
            reasons.IMAGE_NOT_FOUND,
            data['fault']['zun_object.data']['exception_message'])

    def test_a_delete_end_says_deleted_and_holds_nothing(self):
        notifications.notify(
            self.context,
            self._container(status=consts.DELETING,
                            task_state=consts.CONTAINER_DELETING),
            'delete', 'end')

        _name, data = _data(self.versioned.info.call_args)
        self.assertEqual('deleted', data['state'])
        self.assertEqual('shutdown', data['power_state'])
        self.assertIsNone(data['held'])
        self.assertIsNotNone(data['terminated_at'])

    def test_a_running_container_says_what_it_holds(self):
        notifications.notify(self.context, self._container(), 'start', 'end')

        _name, data = _data(self.versioned.info.call_args)
        self.assertEqual({'cpu': 1.0, 'memory': '512', 'disk': 20},
                         data['held']['zun_object.data'])

    def test_a_legacy_false_action_still_sends_versioned(self):
        with notifications.lifecycle(self.context, self._container(),
                                     'reboot', legacy=False):
            pass

        self.assertEqual(['container.reboot.start', 'container.reboot.end'],
                         [c[0][1] for c in
                          self.versioned.info.call_args_list])

    def test_a_bare_rebuilt_is_not_sent_versioned(self):
        """The start it happened in sends start.end already."""
        notifications.notify(self.context, self._container(), 'rebuilt')

        self.versioned.info.assert_not_called()

    def test_a_busy_bus_does_not_fail_the_operation(self):
        self.versioned.info.side_effect = RuntimeError('bus down')

        notifications.notify(self.context, self._container(), 'create',
                             'end')

    def test_nothing_is_built_when_versioned_is_off(self):
        with mock.patch.object(rpc, 'get_versioned_notifier',
                               return_value=None), \
                mock.patch.object(notifications,
                                  '_versioned_fields') as fields:
            notifications.notify(self.context, self._container(), 'create',
                                 'end')
            notifications.notify_state_change(
                self.context, self._container(), {'status': 'Stopped'},
                before={'status': 'Running'})

        fields.assert_not_called()


class TestLegacyUnchanged(VersionedTestCase):
    """What ceilometer reads is not changed by the versioned existing."""

    def test_legacy_false_sends_no_unversioned(self):
        legacy = mock.Mock()
        with mock.patch.object(rpc, 'get_notifier', return_value=legacy):
            with notifications.lifecycle(self.context, self._container(),
                                         'kill', legacy=False):
                pass
            notifications.notify_error(self.context, self._container(),
                                       'kill', RuntimeError('x'),
                                       legacy=False)

        legacy.info.assert_not_called()
        legacy.error.assert_not_called()

    def test_an_action_sends_both_when_both_are_on(self):
        legacy = mock.Mock()
        with mock.patch.object(rpc, 'get_notifier', return_value=legacy):
            notifications.notify(self.context, self._container(), 'stop',
                                 'end')

        self.assertEqual('container.stop.end', legacy.info.call_args[0][1])
        self.assertEqual('container.stop.end',
                         self.versioned.info.call_args[0][1])


class TestUpdate(VersionedTestCase):

    def test_state_update_has_the_old_and_new_state(self):
        container = self._container(status=consts.STOPPED)

        notifications.notify_state_change(
            self.context, container, {'status': consts.STOPPED},
            before={'status': consts.RUNNING, 'task_state': None,
                    'container_id': 'ddcb39a3fcec'})

        call = self.versioned.info.call_args
        self.assertEqual('container.update', call[0][1])
        name, data = _data(call)
        self.assertEqual('ContainerUpdatePayload', name)
        self.assertEqual(
            {'old_state': 'running', 'state': 'stopped',
             'old_task_state': None, 'new_task_state': None,
             'reason': 'exited'},
            data['state_update']['zun_object.data'])
        self.assertEqual('shutdown', data['power_state'])

    def test_the_exit_code_comes_with_the_exit(self):
        container = self._container(status=consts.STOPPED, exit_code=137)

        notifications.notify_state_change(
            self.context, container, {'status': consts.STOPPED},
            before={'status': consts.RUNNING})

        _name, data = _data(self.versioned.info.call_args)
        self.assertEqual(137, data['exit_code'])

    def test_unknown_old_values_are_null_not_guessed(self):
        notifications.notify_state_change(
            self.context, self._container(), {'status': consts.RUNNING})

        _name, data = _data(self.versioned.info.call_args)
        self.assertIsNone(
            data['state_update']['zun_object.data']['old_state'])

    def test_a_status_set_to_what_it_was_sends_nothing(self):
        # A show writes back every status it reads; a tenant polling a
        # running container is not a state change.
        container = self._container(status=consts.RUNNING, exit_code=None)

        notifications.notify_state_change(
            self.context, container, {'status': consts.RUNNING},
            before={'status': consts.RUNNING, 'task_state': None,
                    'container_id': 'ddcb39a3fcec', 'exit_code': None})

        self.versioned.info.assert_not_called()

    def test_a_new_exit_code_alone_is_sent(self):
        container = self._container(status=consts.STOPPED, exit_code=1)

        notifications.notify_state_change(
            self.context, container,
            {'status': consts.STOPPED, 'exit_code': 1},
            before={'status': consts.STOPPED, 'task_state': None,
                    'container_id': 'ddcb39a3fcec', 'exit_code': 0})

        _name, data = _data(self.versioned.info.call_args)
        self.assertEqual(1, data['exit_code'])

    def test_a_change_nothing_reads_sends_nothing(self):
        notifications.notify_state_change(
            self.context, self._container(), {'image': 'busybox'},
            before={'status': consts.RUNNING})

        self.versioned.info.assert_not_called()


class TestRestart(VersionedTestCase):

    def test_a_runtime_container_replaced_outside_an_operation(self):
        container = self._container(container_id='new')

        notifications.notify_state_change(
            self.context, container, {'container_id': 'new'},
            before={'status': consts.STOPPED, 'task_state': None,
                    'container_id': 'old'})

        self.assertEqual(['container.restart'],
                         [c[0][1] for c in
                          self.versioned.info.call_args_list])

    def test_not_when_an_operation_replaced_it(self):
        """A start or a rebuild sends its own action."""
        container = self._container(
            container_id='new', task_state=consts.CONTAINER_STARTING)

        notifications.notify_state_change(
            self.context, container, {'container_id': 'new'},
            before={'status': consts.STOPPED,
                    'task_state': consts.CONTAINER_STARTING,
                    'container_id': 'old'})

        self.versioned.info.assert_not_called()

    def test_not_for_the_first_container_a_create_makes(self):
        notifications.notify_state_change(
            self.context, self._container(container_id='new'),
            {'container_id': 'new'},
            before={'status': consts.CREATING, 'task_state': None,
                    'container_id': None})

        self.versioned.info.assert_not_called()


class TestCapsule(VersionedTestCase):

    def test_a_capsule_names_its_children_and_they_name_it(self):
        capsule = objects.Capsule(self.context)
        member = objects.CapsuleContainer(self.context)
        for obj, uuid in ((capsule, UUID),
                          (member, '6d1c3c1a-6f43-4d8d-9a8b-5a9f3b1c2d3e')):
            template = self._container(uuid=uuid)
            for field in ('uuid', 'container_id', 'name', 'project_id',
                          'user_id', 'image', 'cpu', 'memory', 'disk',
                          'status', 'status_reason', 'task_state', 'host',
                          'labels', 'addresses', 'restart_policy', 'runtime',
                          'exit_code', 'created_at', 'started_at',
                          'updated_at'):
                setattr(obj, field, getattr(template, field))
        capsule.containers = [member]
        capsule.init_containers = []

        notifications.notify(self.context, capsule, 'create', 'end')

        calls = self.versioned.info.call_args_list
        self.assertEqual(['capsule.create.end',
                          'capsule.container.create.end'],
                         [c[0][1] for c in calls])
        _name, parent = _data(calls[0])
        _name, child = _data(calls[1])
        self.assertEqual('capsule', parent['container_type'])
        self.assertEqual([member.uuid], parent['children'])
        self.assertEqual('capsule_container', child['container_type'])
        self.assertEqual(UUID, child['capsule_uuid'])


class TestSaveReportsThePreviousRow(base.DbTestCase):
    """The old state is read under the update's row lock."""

    def test_update_container_returns_what_it_replaced(self):
        record = utils.create_test_container(context=self.context,
                                             status=consts.RUNNING,
                                             task_state=None)

        row = self.dbapi.update_container(
            self.context, consts.TYPE_CONTAINER, record.uuid,
            {'status': consts.STOPPED,
             'task_state': consts.CONTAINER_STOPPING})

        self.assertEqual({'status': consts.RUNNING, 'task_state': None,
                          'container_id': record.container_id,
                          'exit_code': record.exit_code,
                          'restart_count': None, 'oom_killed': None,
                          'health': None, 'finished_at': None,
                          'started_at': record.started_at,
                          'sequence': None},
                         row.zun_previous)

    def test_a_change_of_state_takes_the_next_number(self):
        # Notifications of one container arrive through several
        # partitions; the number is what puts them back in order.
        record = utils.create_test_container(context=self.context,
                                             status=consts.RUNNING,
                                             task_state=None)

        def write(values):
            return self.dbapi.update_container(
                self.context, consts.TYPE_CONTAINER, record.uuid,
                values).sequence

        self.assertEqual(1, write({'status': consts.STOPPED,
                                   'exit_code': 3}))
        # Written again as it is: nothing changed, nothing is numbered.
        self.assertEqual(1, write({'status': consts.STOPPED,
                                   'exit_code': 3}))
        self.assertEqual(1, write({'status_detail': 'Exited(3)'}))
        self.assertEqual(2, write({'status': consts.RUNNING,
                                   'restart_count': 1}))
        # The run the restart led to, found at a later look: nothing
        # else moved, and it is a restart to whoever reads this.
        began = datetime.datetime(2026, 12, 11, 4, 34, 21)
        self.assertEqual(3, write({'started_at': began}))
        # The same moment given back with a zone is the same moment.
        self.assertEqual(3, write({'started_at': began.replace(
            tzinfo=datetime.timezone.utc)}))

    def test_a_look_that_is_behind_is_not_written(self):
        record = utils.create_test_container(context=self.context,
                                             status=consts.RUNNING,
                                             task_state=None)
        first = self.dbapi.update_container(
            self.context, consts.TYPE_CONTAINER, record.uuid,
            {'status': consts.STOPPED, 'exit_code': 3})
        self.assertEqual(1, first.sequence)

        # From a copy read before that write: it says the record was at
        # no change at all.
        late = self.dbapi.update_container(
            self.context, consts.TYPE_CONTAINER, record.uuid,
            {'status': consts.RUNNING}, if_sequence=None)

        self.assertTrue(late.zun_refused)
        self.assertEqual((consts.STOPPED, 1), (late.status, late.sequence))
        # And one from where the record is, is.
        fresh = self.dbapi.update_container(
            self.context, consts.TYPE_CONTAINER, record.uuid,
            {'status': consts.RUNNING}, if_sequence=1)
        self.assertEqual((consts.RUNNING, 2), (fresh.status, fresh.sequence))

    def test_a_refused_save_says_so_and_announces_nothing(self):
        record = utils.create_test_container(context=self.context,
                                             status=consts.RUNNING,
                                             task_state=None)
        behind = objects.Container.get_by_uuid(self.context, record.uuid)
        ahead = objects.Container.get_by_uuid(self.context, record.uuid)
        ahead.status = consts.STOPPED
        ahead.save(self.context)

        behind.status = consts.RESTARTING
        with mock.patch.object(notifications,
                               'notify_state_change') as told:
            written = behind.save(self.context, if_unmoved=True)

        self.assertIs(False, written)
        told.assert_not_called()
        self.assertEqual(consts.STOPPED, objects.Container.get_by_uuid(
            self.context, record.uuid).status)

    def test_a_save_learns_the_number_its_write_took(self):
        record = utils.create_test_container(context=self.context,
                                             status=consts.RUNNING,
                                             task_state=None)
        container = objects.Container.get_by_uuid(self.context, record.uuid)
        container.status = consts.STOPPED
        container.exit_code = 3

        with mock.patch.object(rpc, 'get_versioned_notifier') as notifier:
            container.save(self.context)

        self.assertEqual(1, container.sequence)
        _name, data = _data(notifier.return_value.info.call_args)
        self.assertEqual(1, data['sequence'])
        self.assertEqual({}, container.obj_get_changes())

    def test_save_hands_it_to_the_notification(self):
        record = utils.create_test_container(context=self.context,
                                             status=consts.RUNNING)
        container = objects.Container.get_by_uuid(self.context, record.uuid)
        container.status = consts.STOPPED

        with mock.patch.object(notifications,
                               'notify_state_change') as notify:
            container.save()

        self.assertEqual(consts.RUNNING,
                         notify.call_args[1]['before']['status'])
