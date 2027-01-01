#    Copyright 2016 IBM Corp.
#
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

import base64
import contextlib
import datetime
import threading
import time
from unittest import mock

from io import StringIO
import oslo_messaging as messaging
from oslo_utils import timeutils
from oslo_utils import uuidutils

from zun.common import consts
from zun.common import exception
from zun.compute import claims
from zun.compute import manager
from zun.compute import reasons
import zun.conf
from zun.image import cache as image_cache
from zun import objects
from zun.objects.container import Container
from zun.objects.container_action import ContainerAction
from zun.objects.container_action import ContainerActionEvent
from zun.objects.exec_instance import ExecInstance
from zun.objects.image import Image
from zun.objects.volume_mapping import VolumeMapping
from zun.objects.zun_network import ZunNetwork
from zun.tests import base
from zun.tests.unit.container.fake_driver import FakeDriver as fake_driver
from zun.tests.unit.db import utils

DIGEST = 'sha256:' + '1' * 64


class FakeResourceTracker(object):

    def __init__(self, *args, **kwargs):
        self.compute_node = mock.MagicMock()

    def container_claim(self, context, container, pci_requests, limits):
        return claims.NopClaim()

    def container_update_claim(self, context, container, old_container,
                               limits):
        return claims.NopClaim()

    def remove_usage_from_container(self, contxt, context, is_remmoved=True):
        pass


class FakeVolumeMapping(object):

    def __init__(self):
        self.__class__.volumes = []
        self.volume_provider = 'fake_provider'
        self.container_path = 'fake_path'
        self.container_uuid = 'fake-cid'
        self.cinder_volume_id = 'fake-vid'
        self.volume_id = 123
        self.connection_info = None
        self.auto_remove = False
        self.uuid = 'fake-uuid'
        self.volume = mock.Mock()
        self.volume.refresh.side_effect = self._volume_refresh

    def _volume_refresh(self):
        self.connection_info = 'refresh-info'

    def create(self, context):
        self.__class__.volumes.append(self)

    def destroy(self):
        self.__class__.volumes.remove(self)

    def obj_attr_is_set(self, name):
        return bool(self.__class__.volumes)

    @classmethod
    def list_by_container(cls, context, container_id):
        return cls.volumes

    @classmethod
    def list_by_cinder_volume(cls, context, volume_id):
        return cls.volumes

    @classmethod
    def count(cls, context, **filters):
        return len(cls.volumes)


class TestManager(base.TestCase):

    def setUp(self):
        super(TestManager, self).setUp()
        p = mock.patch('zun.scheduler.client.report.SchedulerReportClient')
        p.start()
        self.addCleanup(p.stop)

        # A thread that sleeps and then asks the database.
        p = mock.patch.object(manager.Manager, '_collect_removed_soon')
        self.collect_soon = p.start()
        self.addCleanup(p.stop)

        # Every start looks for volumes that wait for it.
        p = mock.patch('zun.volume.at_start.waiting_of', return_value=[])
        p.start()
        self.addCleanup(p.stop)

        p = mock.patch.object(manager.image_guard, 'pulling')
        self.pulling = p.start()
        self.pulling.return_value.__exit__.return_value = None
        self.addCleanup(p.stop)

        zun.conf.CONF.set_override('container_driver', 'fake')
        zun.conf.CONF.set_override('capsule_driver', 'fake')
        self.compute_manager = manager.Manager()
        self.compute_manager._resource_tracker = FakeResourceTracker()

    @mock.patch.object(manager.utils, 'execute')
    @mock.patch.object(manager.Manager, '_reclaim_orphan_mounts')
    @mock.patch.object(VolumeMapping, 'list')
    def test_reclaim_node_resources_never_scans_shared_rbd_devices(
            self, mock_list, mock_reclaim_mounts, mock_execute):
        mapping = mock.Mock()
        mapping.volume.uuid = 'mapping-uuid'
        mock_list.return_value = [mapping]

        self.compute_manager.reclaim_orphan_node_resources(self.context)

        mock_reclaim_mounts.assert_called_once()
        mock_execute.assert_not_called()

    @mock.patch.object(manager.objects.Capsule, 'list')
    @mock.patch.object(manager.objects.Container, 'list')
    @mock.patch.object(manager.neutron, 'NeutronAPI')
    def test_reclaim_orphan_ports_knows_capsules(self, mock_neutron_api,
                                                 mock_containers,
                                                 mock_capsules):
        # Container.list answers TYPE_CONTAINER rows only; a capsule's port
        # carries the capsule's uuid, which is in Capsule.list alone. A sweep
        # that asked only the first would take every down capsule port for an
        # orphan's -- a capsule mid-rebuild, say.
        mock_containers.return_value = [mock.Mock(uuid='container-1')]
        mock_capsules.return_value = [mock.Mock(uuid='capsule-1')]

        def port(device_id):
            return {'id': 'port-of-' + device_id, 'device_id': device_id,
                    'status': 'DOWN', 'created_at': '2020-01-01T00:00:00Z',
                    'description': manager.neutron.PORT_OWNER_PREFIX + 'x'}

        api = mock_neutron_api.return_value
        api.list_ports.return_value = {'ports': [
            port('container-1'), port('capsule-1'), port('gone-1')]}

        self.compute_manager.reclaim_orphan_ports(self.context)

        api.delete_port.assert_called_once_with('port-of-gone-1')

    def _sync(self, driver, capsule_driver):
        mgr = self.compute_manager
        mgr.driver = driver
        mgr.capsule_driver = capsule_driver
        with mock.patch.object(manager.objects.Capsule, 'list_by_host',
                               return_value=['capsule']), \
                mock.patch.object(manager.objects.Container, 'list_by_host',
                                  return_value=['container']), \
                mock.patch.object(mgr, '_release_those_found_stopped'), \
                mock.patch.object(mgr, '_release_capsules_that_finished'):
            mgr.sync_container_state(self.context)

    def test_capsules_are_synced_by_the_capsule_driver(self):
        # docker for containers and CRI for capsules. Given to docker, a
        # capsule's exit was never seen and its restart policy never acted on.
        docker = mock.Mock(spec=manager.driver_module.ContainerDriver)
        docker.update_containers_states = mock.Mock()
        cri = mock.Mock()
        self._sync(docker, cri)
        docker.update_containers_states.assert_called_once_with(
            self.context, ['container'], self.compute_manager)
        cri.update_containers_states.assert_called_once_with(
            self.context, ['capsule'], self.compute_manager)

    def test_a_capsule_driver_that_cannot_falls_back(self):
        docker = mock.Mock(spec=manager.driver_module.ContainerDriver)
        docker.update_containers_states = mock.Mock()
        self._sync(docker, mock.Mock(spec=[]))
        self.assertEqual(2, docker.update_containers_states.call_count)

    def _init_containers(self, *containers):
        calls = mock.Mock()
        mgr = self.compute_manager
        local = [mock.Mock(uuid=c.uuid, status=consts.RUNNING)
                 for c in containers]
        with mock.patch.object(manager.objects.Container, 'list_by_host',
                               return_value=list(containers)), \
                mock.patch.object(mgr.driver, 'list',
                                  return_value=(local, [])), \
                mock.patch.object(mgr, '_remount_volume',
                                  calls.remount), \
                mock.patch.object(mgr, 'restore_running_container',
                                  calls.restore), \
                mock.patch.object(mgr, 'container_delete', calls.delete), \
                mock.patch.object(mgr, 'container_start', calls.start), \
                mock.patch.object(mgr, '_resume_capsules'), \
                mock.patch.object(mgr, '_backfill_mac_addresses'), \
                mock.patch.object(Container, 'save'), \
                mock.patch.object(manager.CONF.compute,
                                  'resume_container_state', True):
            mgr.init_containers(self.context)
        return [c[0] for c in calls.mock_calls]

    def test_init_containers_mounts_before_resuming(self):
        # The resumed start runs in a thread of its own and must find the
        # volumes mounted; no restore races it for the same container.
        container = Container(self.context, **utils.get_test_container())
        container.task_state = consts.CONTAINER_STARTING
        self.assertEqual(['remount', 'start'],
                         self._init_containers(container))

    def test_init_containers_leaves_a_deleted_containers_volumes(self):
        container = Container(self.context, **utils.get_test_container())
        container.task_state = consts.CONTAINER_DELETING
        self.assertEqual(['delete'], self._init_containers(container))

    def test_init_containers_restores_an_idle_container(self):
        container = Container(self.context, **utils.get_test_container())
        container.task_state = None
        self.assertEqual(['remount', 'restore'],
                         self._init_containers(container))

    @mock.patch.object(Container, 'save')
    def test_init_container_sets_creating_error(self, mock_save):
        container = Container(self.context, **utils.get_test_container())
        container.status = consts.CREATING
        self.compute_manager._init_container(context=self.context,
                                             container=container)
        self.assertEqual(consts.ERROR, container.status)
        self.assertIsNone(container.task_state)

    @mock.patch.object(Container, 'save')
    def test_init_container_sets_creating_tasks_error(self, mock_save):
        tasks = [consts.CONTAINER_CREATING, consts.IMAGE_PULLING]
        container = Container(self.context, **utils.get_test_container())
        for task in tasks:
            container.task_state = task
            self.compute_manager._init_container(context=self.context,
                                                 container=container)
            self.assertEqual(consts.ERROR, container.status)
            self.assertIsNone(container.task_state)

    @mock.patch.object(manager.Manager, 'container_reboot')
    @mock.patch.object(Container, 'save')
    def test_init_container_retries_reboot(self, mock_save,
                                           mock_container_reboot):
        container = Container(self.context, **utils.get_test_container())
        container.task_state = consts.CONTAINER_REBOOTING
        self.compute_manager._init_container(self.context, container)
        mock_container_reboot.assert_called_once_with(
            self.context, container, zun.conf.CONF.docker.default_timeout)

    @mock.patch.object(manager.Manager, 'container_start')
    @mock.patch.object(Container, 'save')
    def test_init_container_retries_start(self, mock_save,
                                          mock_container_start):
        container = Container(self.context, **utils.get_test_container())
        container.task_state = consts.CONTAINER_STARTING
        container.status = consts.STOPPED
        self.compute_manager._init_container(self.context, container)
        mock_container_start.assert_called_once_with(self.context,
                                                     container)

    @mock.patch.object(manager.Manager, 'container_start')
    @mock.patch.object(Container, 'save')
    def test_container_reboot_after_host_reboot(self, mock_save,
                                                mock_container_start):
        container_1 = Container(self.context, **utils.get_test_container())
        container_1.status = consts.RUNNING
        self.compute_manager.restore_running_container(self.context,
                                                       container_1,
                                                       consts.STOPPED)
        mock_container_start.assert_called_once_with(self.context,
                                                     container_1)

    @mock.patch.object(manager.Manager, 'container_stop')
    @mock.patch.object(Container, 'save')
    def test_init_container_retries_stop(self, mock_save,
                                         mock_container_stop):
        container = Container(self.context, **utils.get_test_container())
        container.task_state = consts.CONTAINER_STOPPING
        self.compute_manager._init_container(self.context, container)
        # The configured runtime timeout, not the number it happens to
        # be: hard-coding it made this fail when the default changed for
        # reasons that had nothing to do with what is asserted here.
        mock_container_stop.assert_called_once_with(
            self.context, container, zun.conf.CONF.docker.default_timeout)

    def test_a_resumed_operation_starts_from_a_cleared_record(self):
        # The resumed operation re-reads the record once it holds the
        # container's lock (_caught_up). Had the interrupted operation's
        # task state been left there, it would read it back, skip setting
        # its own and so never clear it -- nor save what it did: measured,
        # a stop resumed after a restart ended the container and left the
        # record Running, container_stopping, for good.
        cases = [(consts.CONTAINER_STOPPING, 'container_stop'),
                 (consts.CONTAINER_REBOOTING, 'container_reboot'),
                 (consts.CONTAINER_STARTING, 'container_start'),
                 (consts.CONTAINER_PAUSING, 'container_pause'),
                 (consts.CONTAINER_UNPAUSING, 'container_unpause'),
                 (consts.CONTAINER_KILLING, 'container_kill')]
        for task_state, method in cases:
            saved = []
            container = Container(self.context,
                                  **utils.get_test_container())
            container.task_state = task_state

            def save(context=None, container=container):
                saved.append(container.task_state)

            def resume(*args, **kwargs):
                self.assertEqual([None], saved, task_state)

            with mock.patch.object(Container, 'save', side_effect=save,
                                   autospec=False), \
                    mock.patch.object(manager.Manager, method,
                                      side_effect=resume) as resumed:
                self.compute_manager._init_container(self.context,
                                                     container)
            resumed.assert_called_once()

    @mock.patch.object(manager.Manager, 'container_delete')
    @mock.patch.object(Container, 'save')
    def test_init_container_retries_deleting(self, mock_save,
                                             mock_container_delete):
        kw = {'status': consts.DELETING,
              'task_state': None}
        container = Container(self.context, **utils.get_test_container(**kw))
        self.compute_manager._init_container(self.context, container)
        mock_container_delete.assert_called_once_with(self.context, container,
                                                      force=True)

    @mock.patch.object(manager.Manager, 'container_delete')
    @mock.patch.object(Container, 'save')
    def test_init_container_retries_container_delete_task(
            self, mock_save, mock_container_delete):
        container = Container(self.context, **utils.get_test_container())
        container.task_state = consts.CONTAINER_DELETING
        self.compute_manager._init_container(self.context, container)
        mock_container_delete.assert_called_once_with(self.context, container,
                                                      force=True)

    @mock.patch.object(Container, 'save')
    def test_fail_container(self, mock_save):
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager._fail_container(self.context, container,
                                             "Creation Failed")
        self.assertEqual(consts.ERROR, container.status)
        self.assertEqual("Creation Failed", container.status_reason)
        self.assertIsNone(container.task_state)

    @mock.patch.object(Container, 'save')
    def test_fail_container_auto_remove(self, mock_save):
        """--rm means no record survives a failure the tenant already saw."""
        container = Container(self.context, **utils.get_test_container())
        container.auto_remove = True
        self.compute_manager._fail_container(self.context, container,
                                             "Creation Failed",
                                             unset_host=True)
        self.assertEqual(consts.DELETED, container.status)
        self.assertEqual("Creation Failed", container.status_reason)
        self.collect_soon.assert_called_once_with()
        # Kept despite unset_host: delete_unused_containers collects by
        # host, and a row with none is never collected by anyone.
        self.assertIsNotNone(container.host)

    def _through_the_cache(self, **fields):
        """Create a container with an image cache. Returns the mocks."""
        ref = 'harbor.example.com/cache-p/ghcr.io/org/app'
        images = mock.MagicMock()
        images.locate.return_value.__enter__.return_value = image_cache.Found(
            ref + '@' + DIGEST, 'harbor.example.com', 'robot$zun', 'pw')
        values = utils.get_test_container(
            image='ghcr.io/org/app:v1', image_driver='docker', **fields)
        # Of the Container API, which never sets capsule_id; one of a
        # capsule has it.
        if 'capsule_id' not in fields:
            del values['capsule_id']
        container = Container(self.context, **values)
        with mock.patch.object(image_cache, 'get', return_value=images), \
                mock.patch.object(Container, 'save'), \
                mock.patch.object(fake_driver, 'create') as create, \
                mock.patch.object(fake_driver, 'pull_image') as pull:
            pull.return_value = {'image': ref, 'path': None,
                                 'driver': 'docker'}, True
            yield container, images, pull, create
            self.compute_manager._do_container_create_base(
                self.context, container, [], {})

    def _create_of_one_deleted_meanwhile(self, error, record):
        container = Container(self.context, **utils.get_test_container())
        with mock.patch("zun.common.utils.spawn_n",
                               side_effect=lambda f, *a, **k: f()), \
                mock.patch.object(self.compute_manager,
                                  '_wait_for_volumes_available',
                                  side_effect=error), \
                mock.patch.object(self.compute_manager, '_fresh_record',
                                  return_value=record), \
                mock.patch.object(objects.ContainerAction, 'action_finish'), \
                mock.patch.object(manager.LOG, 'info') as said:
            self.compute_manager.container_create(
                self.context, None, [], {}, container, False)
        return said

    def test_a_create_of_one_deleted_meanwhile_is_not_an_error(self):
        # Deleted while it was being made, the create fails on whatever
        # it next writes -- and each was logged with its stack as an
        # unhandled error, a thousand lines for three capsules.
        said = self._create_of_one_deleted_meanwhile(
            exception.ContainerNotFound(container='c'), None)

        self.assertIn('deleted while it was being created',
                      said.call_args[0][0])

    def test_nor_is_a_capsule_given_up_on(self):
        said = self._create_of_one_deleted_meanwhile(
            exception.CapsuleCreateAbandoned(capsule='c'), mock.Mock())

        self.assertIn('deleted while it was being created',
                      said.call_args[0][0])

    def test_a_create_that_failed_of_itself_still_is(self):
        self.assertRaises(
            ValueError, self._create_of_one_deleted_meanwhile,
            ValueError('boom'), mock.Mock())

    def test_container_create_through_the_image_cache(self):
        create_it = contextlib.contextmanager(self._through_the_cache)
        with create_it() as (container, images, pull, create):
            pass
        images.locate.assert_called_once_with(
            container, None, name='ghcr.io/org/app:v1')
        ref = 'harbor.example.com/cache-p/ghcr.io/org/app'
        # Always: what is on the node says nothing about this tenant.
        self.assertEqual((self.context, ref, DIGEST, 'always', 'docker'),
                         pull.call_args[0])
        registry = pull.call_args[1]['registry']
        self.assertEqual(('robot$zun', 'pw'),
                         (registry.username, registry.password))
        image = create.call_args[0][2]
        self.assertEqual((ref, DIGEST), (image['repo'], image['tag']))
        self.assertEqual('ghcr.io/org/app:v1', container.image)
        found = images.locate.return_value.__enter__.return_value
        self.pulling.assert_called_once_with(
            self.compute_manager.driver, container.project_id, found.ref,
            found.size, room=None)

    def test_containers_can_be_left_out_of_the_cache(self):
        # Capsules moved first; those of the Container API wait for theirs.
        self.config(containers=False, group='image_cache')
        create_it = contextlib.contextmanager(self._through_the_cache)
        with create_it() as (container, images, pull, create):
            pass
        images.locate.assert_not_called()
        self.assertEqual((self.context, 'ghcr.io/org/app', 'v1'),
                         pull.call_args[0][:3])
        self.assertEqual('ghcr.io/org/app', create.call_args[0][2]['repo'])

    def test_a_failed_pull_does_not_name_the_cache(self):
        create_it = contextlib.contextmanager(self._through_the_cache)

        def fail():
            with create_it() as (_container, _images, pull, _create):
                pull.side_effect = exception.ZunException(
                    'no harbor.example.com/cache-p/ghcr.io/org/app@' + DIGEST)

        e = self.assertRaises(exception.ZunException, fail)
        self.assertEqual('no ghcr.io/org/app:v1', str(e))

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'pull_image')
    @mock.patch.object(fake_driver, 'create')
    def test_container_create(self, mock_create, mock_pull, mock_save,
                              mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        image = {'image': 'repo', 'path': 'out_path', 'driver': 'glance'}
        mock_pull.return_value = image, False
        self.compute_manager._resource_tracker = FakeResourceTracker()
        networks = []
        volumes = []
        self.compute_manager._do_container_create(self.context, container,
                                                  networks, volumes)
        mock_save.assert_called_with(self.context)
        mock_pull.assert_any_call(self.context, container.image, '',
                                  'always', 'glance', registry=None)
        mock_create.assert_called_once_with(self.context, container, image,
                                            networks, volumes)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_create'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'pull_image')
    @mock.patch.object(manager.Manager, '_fail_container')
    def test_container_create_pull_image_failed_docker_error(
            self, mock_fail, mock_pull, mock_save, mock_event_finish,
            mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_pull.side_effect = exception.DockerError("Pull Failed")
        networks = []
        volumes = []
        self.assertRaises(exception.DockerError,
                          self.compute_manager._do_container_create,
                          self.context, container, networks, volumes)
        mock_fail.assert_called_once_with(self.context,
                                          container, reasons.IMAGE_NOT_PULLED)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_create'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(manager.Manager, '_fail_container')
    def test_an_image_name_that_is_none_fails_the_container(
            self, mock_fail, mock_save, mock_event_finish, mock_event_start):
        # Left as it was, it stayed in Creating for good.
        container = Container(self.context,
                              **utils.get_test_container(image='UPPER:1'))
        self.assertRaises(exception.ReferenceInvalidFormat,
                          self.compute_manager._do_container_create,
                          self.context, container, [], [])
        mock_fail.assert_called_once_with(self.context, container,
                                          reasons.IMAGE_NAME_INVALID)

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'pull_image')
    @mock.patch.object(manager.Manager, '_fail_container')
    def test_container_create_pull_image_failed_image_not_found(
            self, mock_fail, mock_pull, mock_save, mock_event_finish,
            mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_pull.side_effect = exception.ImageNotFound("Image Not Found")
        networks = []
        volumes = []
        self.assertRaises(exception.ImageNotFound,
                          self.compute_manager._do_container_create,
                          self.context, container, networks, volumes)
        mock_fail.assert_called_once_with(self.context,
                                          container, reasons.IMAGE_NOT_FOUND)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_create'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'pull_image')
    @mock.patch.object(manager.Manager, '_fail_container')
    def test_container_create_pull_image_failed_zun_exception(
            self, mock_fail, mock_pull, mock_save, mock_event_finish,
            mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_pull.side_effect = exception.ZunException(
            message="Image Not Found")
        networks = []
        volumes = []
        self.assertRaises(
            exception.ZunException,
            self.compute_manager._do_container_create,
            self.context, container, networks, volumes)
        mock_fail.assert_called_once_with(self.context,
                                          container, reasons.IMAGE_NOT_PULLED)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_create'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'pull_image')
    @mock.patch.object(fake_driver, 'create')
    @mock.patch.object(manager.Manager, '_fail_container')
    def test_container_create_docker_create_failed(
            self, mock_fail, mock_create, mock_pull, mock_save,
            mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        image = {'image': 'repo', 'path': 'out_path', 'driver': 'glance',
                 'repo': 'test', 'tag': 'testtag'}
        mock_pull.return_value = image, False
        mock_create.side_effect = exception.DockerError("Creation Failed")
        self.compute_manager._resource_tracker = FakeResourceTracker()
        networks = []
        volumes = []
        self.assertRaises(exception.DockerError,
                          self.compute_manager._do_container_create,
                          self.context, container, networks, volumes)
        mock_fail.assert_called_once_with(
            self.context, container, reasons.NOT_CREATED, unset_host=True)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_create'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch('zun.common.utils.spawn_n')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(VolumeMapping, 'count',
                       side_effect=FakeVolumeMapping.count)
    @mock.patch.object(VolumeMapping, 'list_by_container',
                       side_effect=FakeVolumeMapping.list_by_container)
    @mock.patch.object(fake_driver, 'pull_image')
    @mock.patch.object(fake_driver, 'detach_volume')
    @mock.patch.object(fake_driver, 'attach_volume')
    @mock.patch.object(fake_driver, 'is_volume_available')
    @mock.patch.object(fake_driver, 'create')
    @mock.patch.object(fake_driver, 'start')
    def test_container_run(
            self, mock_start, mock_create,
            mock_is_volume_available, mock_attach_volume,
            mock_detach_volume, mock_pull, mock_list_by_container, mock_count,
            mock_save, mock_spawn_n, mock_action_finish, mock_event_finish,
            mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        image = {'image': 'repo', 'path': 'out_path', 'driver': 'glance'}
        mock_create.return_value = container
        mock_pull.return_value = image, False
        mock_is_volume_available.return_value = True, False
        mock_spawn_n.side_effect = lambda f, *x, **y: f(*x, **y)
        container.status = 'Stopped'
        self.compute_manager._resource_tracker = FakeResourceTracker()
        networks = []
        volumes = {container.uuid: [FakeVolumeMapping()]}
        self.compute_manager.container_create(
            self.context,
            requested_networks=networks,
            requested_volumes=volumes,
            container=container,
            limits=None, run=True)
        mock_save.assert_called_with(self.context)
        mock_pull.assert_any_call(self.context, container.image, '',
                                  'always', 'glance', registry=None)
        mock_create.assert_called_once_with(self.context, container, image,
                                            networks, volumes)
        mock_start.assert_called_once_with(self.context, container)
        mock_attach_volume.assert_called_once()
        mock_detach_volume.assert_not_called()
        mock_is_volume_available.assert_called_once()
        self.assertEqual(1, len(FakeVolumeMapping.volumes))

    @mock.patch.object(fake_driver, 'delete_volume')
    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch('zun.common.utils.spawn_n')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(VolumeMapping, 'count',
                       side_effect=FakeVolumeMapping.count)
    @mock.patch.object(VolumeMapping, 'list_by_cinder_volume',
                       side_effect=FakeVolumeMapping.list_by_cinder_volume)
    @mock.patch.object(VolumeMapping, 'list_by_container',
                       side_effect=FakeVolumeMapping.list_by_container)
    @mock.patch.object(fake_driver, 'pull_image')
    @mock.patch.object(fake_driver, 'detach_volume')
    @mock.patch.object(fake_driver, 'attach_volume')
    @mock.patch.object(fake_driver, 'is_volume_available')
    @mock.patch.object(fake_driver, 'create')
    @mock.patch.object(fake_driver, 'start')
    def test_attach_failure_deletes_made_volume_of_mount_not_reached(
            self, mock_start, mock_create,
            mock_is_volume_available, mock_attach_volume,
            mock_detach_volume, mock_pull, mock_list_by_container,
            mock_list_by_volume, mock_count, mock_save,
            mock_spawn_n, mock_action_finish, mock_event_finish,
            mock_event_start, mock_delete_volume):
        # The tenant's own volume fails to attach first; the one Zun made
        # from a size for the next mount is never attached, has no
        # mapping, and must not outlive the container.
        mock_is_volume_available.return_value = True, False
        mock_attach_volume.side_effect = base.TestingException("fake")
        container = Container(self.context, **utils.get_test_container())
        own = FakeVolumeMapping()
        own.cinder_volume_id = 'own-vid'
        made = FakeVolumeMapping()
        made.cinder_volume_id = 'made-vid'
        made.auto_remove = True
        mock_spawn_n.side_effect = lambda f, *x, **y: f(*x, **y)
        self.compute_manager._resource_tracker = FakeResourceTracker()
        self.assertRaises(
            base.TestingException,
            self.compute_manager.container_create,
            self.context,
            requested_networks=[],
            requested_volumes={container.uuid: [own, made]},
            container=container,
            limits=None, run=True)
        mock_attach_volume.assert_called_once_with(mock.ANY, own,
                                                   container=mock.ANY)
        mock_delete_volume.assert_called_once_with(mock.ANY, made)
        self.assertEqual(0, len(FakeVolumeMapping.volumes))

    @mock.patch.object(fake_driver, 'delete_volume')
    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch('zun.common.utils.spawn_n')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(VolumeMapping, 'count',
                       side_effect=FakeVolumeMapping.count)
    @mock.patch.object(VolumeMapping, 'list_by_cinder_volume',
                       side_effect=FakeVolumeMapping.list_by_cinder_volume)
    @mock.patch.object(VolumeMapping, 'list_by_container',
                       side_effect=FakeVolumeMapping.list_by_container)
    @mock.patch.object(fake_driver, 'pull_image')
    @mock.patch.object(fake_driver, 'detach_volume')
    @mock.patch.object(fake_driver, 'attach_volume')
    @mock.patch.object(fake_driver, 'is_volume_available')
    @mock.patch.object(fake_driver, 'create')
    @mock.patch.object(fake_driver, 'start')
    def test_container_run_driver_attach_failed(
            self, mock_start, mock_create,
            mock_is_volume_available, mock_attach_volume,
            mock_detach_volume, mock_pull, mock_list_by_container,
            mock_list_by_volume, mock_count, mock_save,
            mock_spawn_n, mock_action_finish, mock_event_finish,
            mock_event_start, mock_delete_volume):
        mock_is_volume_available.return_value = True, False
        mock_attach_volume.side_effect = [None, base.TestingException("fake")]
        container = Container(self.context, **utils.get_test_container())
        vol = FakeVolumeMapping()
        vol.auto_remove = True
        vol2 = FakeVolumeMapping()
        vol2.auto_remove = True
        image = {'image': 'repo', 'path': 'out_path', 'driver': 'glance'}
        mock_create.return_value = container
        mock_pull.return_value = image, False
        mock_spawn_n.side_effect = lambda f, *x, **y: f(*x, **y)
        container.status = 'Stopped'
        self.compute_manager._resource_tracker = FakeResourceTracker()
        networks = []
        volumes = {container.uuid: [vol, vol2]}
        self.assertRaises(
            base.TestingException,
            self.compute_manager.container_create,
            self.context,
            requested_networks=networks,
            requested_volumes=volumes,
            container=container,
            limits=None, run=True)
        mock_save.assert_called_with(self.context)
        mock_pull.assert_not_called()
        mock_create.assert_not_called()
        mock_start.assert_not_called()
        mock_attach_volume.assert_has_calls([
            mock.call(mock.ANY, vol, container=mock.ANY),
            mock.call(mock.ANY, vol2, container=mock.ANY)])
        mock_detach_volume.assert_has_calls([
            mock.call(mock.ANY, vol)])
        self.assertEqual(0, len(FakeVolumeMapping.volumes))

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch('zun.common.utils.spawn_n')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(VolumeMapping, 'count',
                       side_effect=FakeVolumeMapping.count)
    @mock.patch.object(VolumeMapping, 'list_by_cinder_volume',
                       side_effect=FakeVolumeMapping.list_by_cinder_volume)
    @mock.patch.object(VolumeMapping, 'list_by_container',
                       side_effect=FakeVolumeMapping.list_by_container)
    @mock.patch.object(fake_driver, 'detach_volume')
    @mock.patch.object(fake_driver, 'attach_volume')
    @mock.patch.object(fake_driver, 'is_volume_available')
    @mock.patch.object(fake_driver, 'pull_image')
    def test_container_run_image_not_found(
            self, mock_pull, mock_is_volume_available,
            mock_attach_volume, mock_detach_volume,
            mock_list_by_container, mock_list_by_volume, mock_count,
            mock_save, mock_spawn_n, mock_action_finish, mock_event_finish,
            mock_event_start):
        container_dict = utils.get_test_container(
            image='test:latest', image_driver='docker',
            image_pull_policy='ifnotpresent')
        container = Container(self.context, **container_dict)
        mock_is_volume_available.return_value = True, False
        mock_pull.side_effect = exception.ImageNotFound(
            message="Image Not Found")
        mock_spawn_n.side_effect = lambda f, *x, **y: f(*x, **y)
        networks = []
        volumes = {container.uuid: [FakeVolumeMapping()]}
        self.assertRaises(
            exception.ImageNotFound,
            self.compute_manager.container_create,
            self.context,
            requested_networks=networks,
            requested_volumes=volumes,
            container=container,
            limits=None, run=True)
        mock_save.assert_called_with(self.context)
        self.assertEqual('Error', container.status)
        self.assertEqual(reasons.IMAGE_NOT_FOUND, container.status_reason)
        mock_pull.assert_called_once_with(self.context, 'test', 'latest',
                                          'ifnotpresent', 'docker',
                                          registry=None)
        mock_attach_volume.assert_called_once()
        mock_detach_volume.assert_called_once()
        mock_is_volume_available.assert_called_once()
        self.assertEqual(0, len(FakeVolumeMapping.volumes))

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch('zun.common.utils.spawn_n')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(VolumeMapping, 'count',
                       side_effect=FakeVolumeMapping.count)
    @mock.patch.object(VolumeMapping, 'list_by_cinder_volume',
                       side_effect=FakeVolumeMapping.list_by_cinder_volume)
    @mock.patch.object(VolumeMapping, 'list_by_container',
                       side_effect=FakeVolumeMapping.list_by_container)
    @mock.patch.object(fake_driver, 'detach_volume')
    @mock.patch.object(fake_driver, 'attach_volume')
    @mock.patch.object(fake_driver, 'is_volume_available')
    @mock.patch.object(fake_driver, 'pull_image')
    def test_container_run_image_pull_exception_raised(
            self, mock_pull, mock_is_volume_available,
            mock_attach_volume, mock_detach_volume,
            mock_list_by_container, mock_list_by_volume, mock_count,
            mock_save, mock_spawn_n, mock_action_finish, mock_event_finish,
            mock_event_start):
        container_dict = utils.get_test_container(
            image='test:latest', image_driver='docker',
            image_pull_policy='ifnotpresent')
        container = Container(self.context, **container_dict)
        mock_is_volume_available.return_value = True, False
        mock_pull.side_effect = exception.ZunException(
            message="Image Not Found")
        mock_spawn_n.side_effect = lambda f, *x, **y: f(*x, **y)
        networks = []
        volumes = {container.uuid: [FakeVolumeMapping()]}
        self.assertRaises(
            exception.ZunException,
            self.compute_manager.container_create,
            self.context,
            requested_networks=networks,
            requested_volumes=volumes,
            container=container,
            limits=None, run=True)
        mock_save.assert_called_with(self.context)
        self.assertEqual('Error', container.status)
        self.assertEqual(reasons.IMAGE_NOT_PULLED, container.status_reason)
        mock_pull.assert_called_once_with(self.context, 'test', 'latest',
                                          'ifnotpresent', 'docker',
                                          registry=None)
        mock_attach_volume.assert_called_once()
        mock_detach_volume.assert_called_once()
        mock_is_volume_available.assert_called_once()
        self.assertEqual(0, len(FakeVolumeMapping.volumes))

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch('zun.common.utils.spawn_n')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(VolumeMapping, 'count',
                       side_effect=FakeVolumeMapping.count)
    @mock.patch.object(VolumeMapping, 'list_by_cinder_volume',
                       side_effect=FakeVolumeMapping.list_by_cinder_volume)
    @mock.patch.object(VolumeMapping, 'list_by_container',
                       side_effect=FakeVolumeMapping.list_by_container)
    @mock.patch.object(fake_driver, 'detach_volume')
    @mock.patch.object(fake_driver, 'attach_volume')
    @mock.patch.object(fake_driver, 'is_volume_available')
    @mock.patch.object(fake_driver, 'pull_image')
    def test_container_run_image_pull_docker_error(
            self, mock_pull, mock_is_volume_available,
            mock_attach_volume, mock_detach_volume,
            mock_list_by_container, mock_list_by_volume, mock_count,
            mock_save, mock_spawn_n, mock_action_finish, mock_event_finish,
            mock_event_start):
        container_dict = utils.get_test_container(
            image='test:latest', image_driver='docker',
            image_pull_policy='ifnotpresent')
        container = Container(self.context, **container_dict)
        mock_is_volume_available.return_value = True, False
        mock_pull.side_effect = exception.DockerError(
            message="Docker Error occurred")
        mock_spawn_n.side_effect = lambda f, *x, **y: f(*x, **y)
        networks = []
        volumes = {container.uuid: [FakeVolumeMapping()]}
        self.assertRaises(
            exception.DockerError,
            self.compute_manager.container_create,
            self.context,
            requested_networks=networks,
            requested_volumes=volumes,
            container=container,
            limits=None, run=True)
        mock_save.assert_called_with(self.context)
        self.assertEqual('Error', container.status)
        self.assertEqual(reasons.IMAGE_NOT_PULLED, container.status_reason)
        mock_pull.assert_called_once_with(self.context, 'test', 'latest',
                                          'ifnotpresent', 'docker',
                                          registry=None)
        mock_attach_volume.assert_called_once()
        mock_detach_volume.assert_called_once()
        mock_is_volume_available.assert_called_once()
        self.assertEqual(0, len(FakeVolumeMapping.volumes))

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch('zun.common.utils.spawn_n')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(VolumeMapping, 'count',
                       side_effect=FakeVolumeMapping.count)
    @mock.patch.object(VolumeMapping, 'list_by_cinder_volume',
                       side_effect=FakeVolumeMapping.list_by_cinder_volume)
    @mock.patch.object(VolumeMapping, 'list_by_container',
                       side_effect=FakeVolumeMapping.list_by_container)
    @mock.patch.object(fake_driver, 'detach_volume')
    @mock.patch.object(fake_driver, 'attach_volume')
    @mock.patch.object(fake_driver, 'is_volume_available')
    @mock.patch.object(fake_driver, 'pull_image')
    @mock.patch.object(fake_driver, 'create')
    def test_container_run_create_raises_docker_error(
            self, mock_create, mock_pull, mock_is_volume_available,
            mock_attach_volume, mock_detach_volume,
            mock_list_by_container, mock_list_by_volume, mock_count,
            mock_save, mock_spawn_n, mock_action_finish,
            mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        image = {'image': 'repo', 'path': 'out_path', 'driver': 'glance',
                 'repo': 'test', 'tag': 'testtag'}
        mock_pull.return_value = image, True
        mock_is_volume_available.return_value = True, False
        mock_create.side_effect = exception.DockerError(
            message="Docker Error occurred")
        mock_spawn_n.side_effect = lambda f, *x, **y: f(*x, **y)
        self.compute_manager._resource_tracker = FakeResourceTracker()
        networks = []
        volumes = {container.uuid: [FakeVolumeMapping()]}
        self.assertRaises(
            exception.DockerError,
            self.compute_manager.container_create,
            self.context,
            requested_networks=networks,
            requested_volumes=volumes,
            container=container,
            limits=None, run=True)
        mock_save.assert_called_with(self.context)
        self.assertEqual('Error', container.status)
        self.assertEqual(reasons.NOT_CREATED, container.status_reason)
        mock_pull.assert_any_call(self.context, container.image, '',
                                  'always', 'glance', registry=None)
        mock_create.assert_called_once_with(
            self.context, container, image, networks, volumes)
        mock_attach_volume.assert_called_once()
        mock_detach_volume.assert_called_once()
        mock_is_volume_available.assert_called_once()
        self.assertEqual(0, len(FakeVolumeMapping.volumes))

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch('zun.common.utils.spawn_n')
    @mock.patch.object(objects.Capsule, 'save')
    @mock.patch.object(objects.CapsuleContainer, 'list_by_capsule_id')
    @mock.patch.object(objects.CapsuleInitContainer, 'list_by_capsule_id')
    @mock.patch.object(VolumeMapping, 'count',
                       side_effect=FakeVolumeMapping.count)
    @mock.patch.object(VolumeMapping, 'list_by_container',
                       side_effect=FakeVolumeMapping.list_by_container)
    @mock.patch.object(fake_driver, 'pull_image')
    @mock.patch.object(fake_driver, 'detach_volume')
    @mock.patch.object(fake_driver, 'attach_volume')
    @mock.patch.object(fake_driver, 'is_volume_available')
    @mock.patch.object(fake_driver, 'create_capsule')
    @mock.patch.object(fake_driver, 'start')
    def test_capsule_create(
            self, mock_start, mock_create,
            mock_is_volume_available, mock_attach_volume,
            mock_detach_volume, mock_pull, mock_list_by_container, mock_count,
            mock_init_container_list, mock_capsule_container_list,
            mock_save, mock_spawn_n, mock_action_finish, mock_event_finish,
            mock_event_start):
        capsule = objects.Capsule(self.context, **utils.get_test_container())
        image = {'image': 'repo', 'path': 'out_path', 'driver': 'glance'}
        mock_create.return_value = capsule
        container_uuid = uuidutils.generate_uuid()
        container = objects.CapsuleContainer(
            self.context, **utils.get_test_container(uuid=container_uuid))
        mock_capsule_container_list.return_value = [container]
        container_uuid = uuidutils.generate_uuid()
        init_container = objects.CapsuleInitContainer(
            self.context, **utils.get_test_container(uuid=container_uuid))
        mock_init_container_list.return_value = [init_container]
        mock_pull.return_value = image, False
        mock_is_volume_available.return_value = True, False
        # With an init container: a thread of its own, not one of the pool.
        worker = mock.patch('zun.common.utils.spawn_worker',
                            side_effect=lambda f, *x, **y: f(*x, **y))
        worker.start()
        self.addCleanup(worker.stop)
        capsule.status = 'Running'
        self.compute_manager._resource_tracker = FakeResourceTracker()
        networks = []
        volmap1 = FakeVolumeMapping()
        volmap1.uuid = 'fake-uuid-1'
        volmap2 = FakeVolumeMapping()
        volmap2.uuid = 'fake-uuid-2'
        volumes = {container.uuid: [volmap1],
                   init_container.uuid: [volmap2]}

        def attach_volume(context, volmap, container=None):
            volmap.connection_info = 'fake-info'

        mock_attach_volume.side_effect = attach_volume
        self.compute_manager.container_create(
            self.context,
            requested_networks=networks,
            requested_volumes=volumes,
            container=capsule,
            limits=None, run=True)
        mock_save.assert_called_with(self.context)
        # Created is started for a capsule: nothing else stamps it.
        self.assertIsNotNone(capsule.started_at)
        mock_pull.assert_any_call(self.context, capsule.image, '',
                                  'always', 'glance', registry=None)
        mock_create.assert_called_once_with(self.context, capsule, image,
                                            networks, volumes)
        mock_start.assert_called_once_with(self.context, capsule)
        mock_attach_volume.assert_called_once()
        mock_detach_volume.assert_not_called()
        self.assertEqual(2, mock_is_volume_available.call_count)
        self.assertEqual(2, len(FakeVolumeMapping.volumes))

    @mock.patch.object(FakeResourceTracker,
                       'remove_usage_from_container')
    @mock.patch.object(Container, 'destroy')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(VolumeMapping, 'list_by_container')
    @mock.patch.object(fake_driver, 'delete')
    def test_container_delete(
            self, mock_delete, mock_list_by_container, mock_save,
            mock_cnt_destroy, mock_remove_usage):
        mock_list_by_container.return_value = []
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager._do_container_delete(self. context, container,
                                                  False)
        mock_save.assert_called_with(self.context)
        mock_delete.assert_called_once_with(self.context, container, False)
        mock_cnt_destroy.assert_called_once_with(self.context)
        mock_remove_usage.assert_called_once_with(self.context, container,
                                                  True)

    def _held_on_delete(self, recorded_status, started_at=None):
        container = Container(self.context, **utils.get_test_container())
        container.status = consts.DELETING
        record = Container(self.context, **utils.get_test_container())
        record.status = recorded_status
        record.started_at = started_at
        mgr = self.compute_manager
        with mock.patch.object(mgr, '_caught_up', return_value=True), \
                mock.patch.object(mgr, '_fresh_record', return_value=record), \
                mock.patch.object(mgr, '_do_container_delete',
                                  return_value=(None, {})), \
                mock.patch.object(manager.utils, 'spawn_n',
                                  lambda f: f()), \
                mock.patch.object(manager.notifications,
                                  'notify') as notify:
            mgr.container_delete(self.context, container)
        return notify.call_args.kwargs['extra']['held']

    def test_a_delete_counts_what_was_held_until_then(self):
        held = self._held_on_delete(consts.STOPPED)
        self.assertEqual(['cpu', 'disk', 'memory'], sorted(held))

    def test_a_delete_of_what_gave_it_back_counts_nothing(self):
        """The record, not the copy that says Deleting whatever it was."""
        self.assertIsNone(self._held_on_delete(consts.ERROR))

    @mock.patch.object(FakeResourceTracker,
                       'remove_usage_from_container')
    @mock.patch.object(Container, 'destroy')
    @mock.patch.object(manager.Manager, '_fail_container')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'delete')
    def test_container_delete_failed(self, mock_delete, mock_save,
                                     mock_fail, mock_destroy,
                                     mock_remove_usage):
        container = Container(self.context, **utils.get_test_container())
        mock_delete.side_effect = exception.DockerError(
            message="Docker Error occurred")
        self.assertRaises(exception.DockerError,
                          self.compute_manager._do_container_delete,
                          self.context, container, False)
        mock_save.assert_called_with(self.context)
        mock_fail.assert_called_with(self.context,
                                     container, reasons.NOT_DELETED)
        mock_destroy.assert_not_called()
        mock_remove_usage.assert_not_called()

    @mock.patch.object(FakeResourceTracker,
                       'remove_usage_from_container')
    @mock.patch.object(Container, 'destroy')
    @mock.patch.object(manager.Manager, '_fail_container')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(VolumeMapping, 'list_by_container')
    @mock.patch.object(fake_driver, 'delete')
    def test_container_delete_failed_force(self, mock_delete,
                                           mock_list_by_container,
                                           mock_save,
                                           mock_fail, mock_destroy,
                                           mock_remove_usage):
        mock_list_by_container.return_value = []
        container = Container(self.context, **utils.get_test_container())
        mock_delete.side_effect = exception.DockerError(
            message="Docker Error occurred")
        self.compute_manager._do_container_delete(self.context, container,
                                                  True)
        mock_save.assert_called_with(self.context)
        mock_fail.assert_called_with(self.context,
                                     container, reasons.NOT_DELETED)
        mock_destroy.assert_called_once_with(self.context)
        mock_remove_usage.assert_called_once_with(self.context, container,
                                                  True)

    @mock.patch.object(fake_driver, 'show')
    def test_container_show(self, mock_show):
        container = Container(self.context, **utils.get_test_container())
        # As read from the database, and a driver's show hands back the
        # container it was given.
        container.obj_reset_changes()
        mock_show.side_effect = lambda ctx, c: c
        self.compute_manager.container_show(self.context, container)
        mock_show.assert_called_once_with(self.context, container)

    def _removed_by_its_runtime(self, **fields):
        fields = dict({'auto_remove': True, 'status': consts.DELETED,
                       'task_state': None}, **fields)
        container = Container(self.context,
                              **utils.get_test_container(**fields))
        container.obj_reset_changes()
        return container

    @mock.patch.object(manager.utils, 'spawn_n',
                       side_effect=lambda f, *a, **k: f(*a, **k))
    @mock.patch.object(manager.Manager, '_detach_volumes')
    @mock.patch.object(manager.Manager, '_fresh_record')
    def test_volumes_of_a_container_its_runtime_removed_are_released(
            self, mock_fresh, mock_detach, mock_spawn):
        """`--rm`: the volumes at once, the record when its turn comes."""
        container = self._removed_by_its_runtime()
        mock_fresh.return_value = container

        self.compute_manager.release_volumes_of_removed(
            self.context, container)

        mock_detach.assert_called_once_with(self.context, mock.ANY,
                                            reraise=False)
        self.assertEqual(container.uuid, mock_detach.call_args[0][1].uuid)

    @mock.patch.object(manager.utils, 'spawn_n',
                       side_effect=lambda f, *a, **k: f(*a, **k))
    @mock.patch.object(manager.Manager, '_detach_volumes')
    @mock.patch.object(manager.Manager, '_fresh_record')
    def test_volumes_are_released_once_however_often_it_is_shown(
            self, mock_fresh, mock_detach, mock_spawn):
        container = self._removed_by_its_runtime()
        mock_fresh.return_value = container

        for _ in range(3):
            self.compute_manager.release_volumes_of_removed(
                self.context, container)

        self.assertEqual(1, mock_detach.call_count)

    @mock.patch.object(manager.utils, 'spawn_n',
                       side_effect=lambda f, *a, **k: f(*a, **k))
    @mock.patch.object(manager.Manager, '_detach_volumes')
    @mock.patch.object(manager.Manager, '_fresh_record')
    def test_volumes_are_left_to_a_delete_that_got_there_first(
            self, mock_fresh, mock_detach, mock_spawn):
        for current in (None,
                        self._removed_by_its_runtime(
                            task_state=consts.CONTAINER_DELETING)):
            container = self._removed_by_its_runtime(
                uuid=uuidutils.generate_uuid())
            mock_fresh.return_value = current
            self.compute_manager.release_volumes_of_removed(
                self.context, container)

        mock_detach.assert_not_called()

    _ADDRESSES = {'net-1': [
        {'port': 'port-ours', 'addr': '10.0.0.5',
         'preserve_on_delete': False},
        {'port': 'port-theirs', 'addr': '10.0.0.6',
         'preserve_on_delete': True}]}

    @mock.patch.object(manager.neutron, 'NeutronAPI')
    @mock.patch.object(manager.utils, 'spawn_n',
                       side_effect=lambda f, *a, **k: f(*a, **k))
    @mock.patch.object(manager.Manager, '_detach_volumes')
    @mock.patch.object(manager.Manager, '_fresh_record')
    def test_ports_of_a_container_its_runtime_removed_are_released(
            self, mock_fresh, mock_detach, mock_spawn, mock_neutron):
        """`--rm`: its ports at once too, not when the record's turn comes.

        The record of a container its runtime removed is kept for whoever
        reads what it returned, and its ports were kept with it: for up
        to 80 seconds an address nothing was at any more went on being
        resolved under the names of its port, among the addresses of the
        containers still there (production, 2026-12-26: 42 to 66 s).
        """
        container = self._removed_by_its_runtime(addresses=self._ADDRESSES)
        mock_fresh.return_value = container

        self.compute_manager.release_volumes_of_removed(
            self.context, container)

        mock_neutron.return_value.delete_or_unbind_ports \
            .assert_called_once_with({'port-ours', 'port-theirs'},
                                     {'port-ours'})

    @mock.patch.object(manager.neutron, 'NeutronAPI')
    @mock.patch.object(manager.utils, 'spawn_n',
                       side_effect=lambda f, *a, **k: f(*a, **k))
    @mock.patch.object(manager.Manager, '_detach_volumes')
    @mock.patch.object(manager.Manager, '_fresh_record')
    def test_ports_that_cannot_be_released_are_left_to_the_delete(
            self, mock_fresh, mock_detach, mock_spawn, mock_neutron):
        container = self._removed_by_its_runtime(addresses=self._ADDRESSES)
        mock_fresh.return_value = container
        mock_neutron.return_value.delete_or_unbind_ports.side_effect = \
            Exception('neutron is away')

        self.compute_manager.release_volumes_of_removed(
            self.context, container)

        mock_detach.assert_called_once()

    @mock.patch.object(manager.neutron, 'NeutronAPI')
    @mock.patch.object(manager.utils, 'spawn_n',
                       side_effect=lambda f, *a, **k: f(*a, **k))
    @mock.patch.object(manager.Manager, '_detach_volumes')
    @mock.patch.object(manager.Manager, '_fresh_record')
    def test_ports_are_left_to_a_delete_that_got_there_first(
            self, mock_fresh, mock_detach, mock_spawn, mock_neutron):
        container = self._removed_by_its_runtime(addresses=self._ADDRESSES)
        mock_fresh.return_value = self._removed_by_its_runtime(
            addresses=self._ADDRESSES,
            task_state=consts.CONTAINER_DELETING)

        self.compute_manager.release_volumes_of_removed(
            self.context, container)

        mock_neutron.return_value.delete_or_unbind_ports \
            .assert_not_called()

    @mock.patch.object(manager.utils, 'spawn_n')
    def test_volumes_of_any_other_container_are_not_touched(self, mock_spawn):
        """Not removed, or not made to be removed: nothing to release."""
        for fields in ({'auto_remove': False, 'status': consts.DELETED},
                       {'auto_remove': True, 'status': consts.STOPPED},
                       {'auto_remove': False, 'status': consts.ERROR}):
            container = Container(self.context, **utils.get_test_container(
                uuid=uuidutils.generate_uuid(), **fields))
            self.compute_manager.release_volumes_of_removed(
                self.context, container)

        mock_spawn.assert_not_called()

    @mock.patch.object(manager.Manager, 'release_volumes_of_removed')
    @mock.patch.object(fake_driver, 'show')
    def test_a_show_releases_the_volumes_of_what_it_finds_removed(
            self, mock_show, mock_release):
        container = Container(self.context, **utils.get_test_container())
        container.obj_reset_changes()
        mock_show.side_effect = lambda ctx, c: c

        self.compute_manager.container_show(self.context, container)

        mock_release.assert_called_once_with(self.context, container)

    @mock.patch.object(fake_driver, 'show')
    def test_container_show_failed(self, mock_show):
        container = Container(self.context, **utils.get_test_container())
        mock_show.side_effect = exception.DockerError
        self.assertRaises(exception.DockerError,
                          self.compute_manager.container_show,
                          self.context, container)

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch('zun.compute.manager.Manager._get_vol_info')
    @mock.patch('zun.compute.manager.Manager._get_network_info')
    @mock.patch.object(fake_driver, 'pull_image')
    @mock.patch.object(fake_driver, 'check_container_exist')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'create')
    @mock.patch.object(fake_driver, 'delete')
    def test_container_rebuild(self, mock_delete, mock_create,
                               mock_save, mock_check, mock_pull,
                               mock_get_network_info, mock_get_vol_info,
                               mock_action_finish,
                               mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        image = {'image': 'repo', 'path': 'out_path', 'driver': 'glance'}
        mock_pull.return_value = image, False
        container.status = 'Created'
        mock_get_network_info.return_value = []
        mock_get_vol_info.return_value = []
        mock_check.return_value = True
        self.compute_manager._do_container_rebuild(
            self.context, container, False)
        mock_save.assert_called_with(self.context)
        self.assertTrue(mock_create.called)
        mock_delete.assert_called_once_with(self.context, container, True)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        mock_action_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_rebuild'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch('zun.compute.manager.Manager._get_vol_info')
    @mock.patch('zun.compute.manager.Manager._get_network_info')
    @mock.patch.object(manager.Manager, '_fail_container')
    def test_container_rebuild_failed(
            self, mock_fail, mock_get_network_info, mock_get_vol_info,
            mock_save, mock_action_finish, mock_event_finish,
            mock_event_start):
        mock_get_vol_info.return_value = []
        fake_exc = exception.PortNotFound(port='fake-port')
        mock_get_network_info.side_effect = fake_exc
        container = Container(self.context, **utils.get_test_container())
        self.assertRaises(exception.PortNotFound,
                          self.compute_manager._do_container_rebuild,
                          self.context, container, True)
        mock_fail.assert_called_with(self.context,
                                     container, reasons.NOT_REBUILT)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        mock_action_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_rebuild'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'reboot')
    def test_container_reboot(self, mock_reboot, mock_save, mock_event_finish,
                              mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_reboot.return_value = container
        self.compute_manager._do_container_reboot(self.context, container, 10)
        mock_save.assert_called_with(self.context)
        mock_reboot.assert_called_once_with(self.context, container, 10)
        # When it runs from is now: left alone, `docker ps` went on
        # counting from the run before (measured, 2026-12-28).
        self.assertLess(
            timeutils.utcnow() - container.started_at.replace(tzinfo=None),
            datetime.timedelta(seconds=60))
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_reboot'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'reboot')
    def test_container_reboot_failed(self, mock_reboot, mock_save,
                                     mock_event_finish,
                                     mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_reboot.side_effect = exception.DockerError(
            message="Docker Error occurred")
        self.compute_manager._do_container_reboot(self.context, container, 10)
        mock_save.assert_called_with(self.context)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_reboot'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'stop')
    def test_container_stop(self, mock_stop, mock_save, mock_event_finish,
                            mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager._do_container_stop(self.context, container, 10)
        mock_save.assert_called_with(self.context)
        mock_stop.assert_called_once_with(self.context, container, 10)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_stop'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'stop')
    def test_container_stop_failed(self, mock_stop, mock_save,
                                   mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_stop.side_effect = exception.DockerError(
            message="Docker Error occurred")
        self.compute_manager._do_container_stop(self.context, container, 10)
        mock_save.assert_called_with(self.context)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_stop'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'start')
    def test_container_start(self, mock_start, mock_save, mock_event_finish,
                             mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager._do_container_start(self.context, container)
        mock_save.assert_called_with(self.context)
        mock_start.assert_called_once_with(self.context, container)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_start'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(manager.Manager, '_fail_container')
    @mock.patch.object(fake_driver, 'start')
    def test_container_start_failed(self, mock_start,
                                    mock_fail, mock_save, mock_event_finish,
                                    mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_start.side_effect = exception.DockerError(
            message="Docker Error occurred")
        self.assertRaises(exception.DockerError,
                          self.compute_manager._do_container_start,
                          self.context, container)
        mock_save.assert_called_with(self.context)
        mock_fail.assert_called_with(self.context,
                                     container, reasons.NOT_STARTED,
                                     keeps_volumes=True)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_start'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'pause')
    def test_container_pause(self, mock_pause, mock_save,
                             mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager._do_container_pause(self.context, container)
        mock_pause.assert_called_once_with(self.context, container)
        mock_save.assert_called_with(self.context)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_pause'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'pause')
    def test_container_pause_failed(self, mock_pause, mock_save,
                                    mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_pause.side_effect = exception.DockerError(
            message="Docker Error occurred")
        self.compute_manager._do_container_pause(self.context, container)
        mock_save.assert_called_with(self.context)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_pause'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'unpause')
    def test_container_unpause(self, mock_unpause, mock_save,
                               mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager._do_container_unpause(self.context, container)
        mock_unpause.assert_called_once_with(self.context, container)
        mock_save.assert_called_with(self.context)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_unpause'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'unpause')
    def test_container_unpause_failed(self, mock_unpause, mock_save,
                                      mock_event_finish,
                                      mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_unpause.side_effect = exception.DockerError(
            message="Docker Error occurred")
        self.compute_manager._do_container_unpause(self.context, container)
        mock_save.assert_called_with(self.context)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_unpause'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(fake_driver, 'show_logs')
    def test_container_logs_apart(self, mock_logs):
        container = Container(self.context, **utils.get_test_container())
        mock_logs.return_value = [['stderr', b'oops\n']]
        self.assertEqual(
            [['stderr', 'oops\n']],
            self.compute_manager.container_logs_apart(
                self.context, container, True, 3, None))
        mock_logs.assert_called_once_with(
            self.context, container, stderr=True, stdout=True,
            timestamps=True, tail=3, since=None, apart=True)

    @mock.patch.object(fake_driver, 'show_logs')
    def test_container_logs(self, mock_logs):
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager.container_logs(self.context,
                                            container, True, True,
                                            False, 'all', None)
        mock_logs.assert_called_once_with(
            self.context, container, stderr=True, stdout=True,
            timestamps=False, tail='all', since=None)

    @mock.patch.object(fake_driver, 'show_logs')
    def test_container_logs_failed(self, mock_logs):
        container = Container(self.context, **utils.get_test_container())
        mock_logs.side_effect = exception.DockerError
        self.assertRaises(exception.DockerError,
                          self.compute_manager.container_logs,
                          self.context, container, True, True,
                          False, 'all', None)

    @mock.patch.object(fake_driver, 'execute_run')
    @mock.patch.object(fake_driver, 'execute_create')
    def test_container_execute(self, mock_execute_create, mock_execute_run):
        mock_execute_create.return_value = 'fake_exec_id'
        mock_execute_run.return_value = 'fake_output', 'fake_exit_code'
        container = Container(self.context, **utils.get_test_container())
        result = self.compute_manager.container_exec(
            self.context, container, 'fake_cmd', True, False)
        # Base64 on the wire (ExecOutput.as_wire); the API decodes it.
        self.assertEqual(b'fake_output',
                         base64.b64decode(result.get('output_b64')))
        self.assertEqual('fake_exit_code', result.get('exit_code'))
        self.assertIsNone(result.get('exec_id'))
        self.assertIsNone(result.get('token'))
        mock_execute_create.assert_called_once_with(
            self.context, container, 'fake_cmd', False)
        mock_execute_run.assert_called_once_with('fake_exec_id', 'fake_cmd')

    @mock.patch.object(ExecInstance, 'create')
    @mock.patch.object(fake_driver, 'execute_run')
    @mock.patch.object(fake_driver, 'execute_create')
    def test_container_execute_interactive(
            self, mock_execute_create, mock_execute_run, mock_create):
        mock_execute_create.return_value = 'fake_exec_id'
        container = Container(self.context, **utils.get_test_container())
        with mock.patch.object(fake_driver, 'exec_stream_url',
                               create=True,
                               return_value='http://127.0.0.1:10250/exec/x'):
            result = self.compute_manager.container_exec(
                self.context, container, 'fake_cmd', False, True)
        self.assertIsNone(result.get('output'))
        self.assertIsNone(result.get('exit_code'))
        self.assertEqual('fake_exec_id', result.get('exec_id'))
        self.assertIsNotNone(result.get('token'))
        mock_execute_create.assert_called_once_with(
            self.context, container, 'fake_cmd', True)
        mock_execute_run.assert_not_called()

    @mock.patch.object(ExecInstance, 'create')
    @mock.patch.object(fake_driver, 'execute_create')
    def test_interactive_exec_a_runtime_cannot_serve_is_refused(
            self, mock_execute_create, mock_create):
        """A session nothing can dial is worse than no session.

        What stood here was the daemon's own address: no path, a scheme no
        websocket client accepts, and a proxy left holding it that fails
        with a message about schemes rather than about exec. docker serves
        no websocket for exec -- it is an HTTP upgrade on /exec/{id}/start,
        and attach is the only websocket it has -- so a caller is better
        told, and can run the command the other way.
        """
        mock_execute_create.return_value = 'fake_exec_id'
        container = Container(self.context, **utils.get_test_container())

        e = self.assertRaises(messaging.ExpectedException,
                              self.compute_manager.container_exec,
                              self.context, container, 'fake_cmd', False,
                              True)
        # The RPC server answers the exception inside.
        self.assertIs(exception.Conflict, e.exc_info[0])
        mock_create.assert_not_called()

    @mock.patch('zun.compute.manager.LOG')
    @mock.patch.object(fake_driver, 'execute_run')
    @mock.patch.object(fake_driver, 'execute_create')
    def test_an_exec_the_caller_got_wrong_is_not_logged_as_ours(
            self, mock_execute_create, mock_execute_run, mock_log):
        """A conflict or a bad request is answered, not logged with a stack.

        Seen on the testbed: an exec into a capsule whose VM had just died
        came back a 409 as it should, and left a traceback at ERROR in
        zun-compute's log for every call.
        """
        container = Container(self.context, **utils.get_test_container())
        for error in (exception.Conflict('not running'),
                      exception.Invalid('took too long')):
            mock_execute_run.side_effect = error
            e = self.assertRaises(messaging.ExpectedException,
                                  self.compute_manager.container_exec,
                                  self.context, container, 'fake_cmd', True,
                                  False)
            # Marked expected, so the RPC server logs it at DEBUG and
            # answers the exception inside.
            self.assertIs(error, e.exc_info[1])
        mock_log.exception.assert_not_called()
        mock_log.error.assert_not_called()

    @mock.patch.object(fake_driver, 'execute_create')
    def test_container_execute_failed(self, mock_execute_create):
        container = Container(self.context, **utils.get_test_container())
        mock_execute_create.side_effect = exception.DockerError
        self.assertRaises(exception.DockerError,
                          self.compute_manager.container_exec,
                          self.context, container, 'fake_cmd', True, False)

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'kill')
    def test_container_kill(self, mock_kill, mock_save,
                            mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager._do_container_kill(self.context, container, None)
        mock_kill.assert_called_once_with(self.context, container, None)
        mock_save.assert_called_with(self.context)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_kill'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'kill')
    def test_container_kill_failed(self, mock_kill, mock_save,
                                   mock_event_finish,
                                   mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_kill.side_effect = exception.DockerError(
            message="Docker Error occurred")
        self.compute_manager._do_container_kill(self.context, container, None)
        mock_save.assert_called_with(self.context)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_kill'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'update')
    def test_container_update(self, mock_update, mock_save):
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager.container_update(self.context, container,
                                              {'memory': 512})
        mock_save.assert_called_with(self.context)
        mock_update.assert_called_once_with(self.context, container)

    @mock.patch('zun.compute.notifications.rpc.get_notifier')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'update')
    def test_container_update_is_a_resize_lifecycle(self, mock_update,
                                                    mock_save, get_notifier):
        """What was held before and after, the way nova tells a resize."""
        container = Container(self.context,
                              **utils.get_test_container(memory='256'))
        sent = []
        get_notifier.return_value.info.side_effect = (
            lambda ctxt, event_type, payload:
            sent.append((event_type, payload['memory'])))

        self.compute_manager.container_update(self.context, container,
                                              {'memory': '512'})

        self.assertEqual([('container.resize.start', '256'),
                          ('container.resize.end', '512')], sent)

    @mock.patch('zun.compute.notifications.rpc.get_notifier')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'update')
    def test_a_restart_policy_alone_is_no_resize(self, mock_update,
                                                 mock_save, get_notifier):
        container = Container(self.context, **utils.get_test_container())
        policy = {'Name': 'always', 'MaximumRetryCount': '0'}

        self.compute_manager.container_update(
            self.context, container, {'restart_policy': policy})

        self.assertEqual(policy, container.restart_policy)
        mock_update.assert_called_once_with(self.context, container)
        mock_save.assert_called_with(self.context)
        get_notifier.return_value.info.assert_not_called()

    @mock.patch('zun.compute.notifications.rpc.get_notifier')
    @mock.patch.object(fake_driver, 'update')
    def test_a_resize_that_failed_says_so(self, mock_update, get_notifier):
        container = Container(self.context, **utils.get_test_container())
        mock_update.side_effect = exception.DockerError

        self.assertRaises(exception.DockerError,
                          self.compute_manager.container_update,
                          self.context, container, {})

        info = [c.args[1] for c in get_notifier.return_value.info.mock_calls
                if c.args]
        self.assertNotIn('container.resize.end', info)
        self.assertEqual(
            'container.resize.error',
            get_notifier.return_value.error.call_args.args[1])

    @mock.patch.object(fake_driver, 'update')
    def test_container_update_failed(self, mock_update):
        container = Container(self.context, **utils.get_test_container())
        mock_update.side_effect = exception.DockerError
        self.assertRaises(exception.DockerError,
                          self.compute_manager.container_update,
                          self.context, container, {})

    @mock.patch.object(fake_driver, 'update')
    def test_container_update_failed_resources(self, mock_update):
        container = Container(self.context, **utils.get_test_container())
        mock_update.side_effect = exception.ResourcesUnavailable
        self.assertRaises(exception.ResourcesUnavailable,
                          self.compute_manager.container_update,
                          self.context, container, {})

    @mock.patch.object(fake_driver, 'get_websocket_url')
    @mock.patch.object(Container, 'save')
    def test_container_attach_successful(self, mock_save,
                                         mock_get_websocket_url):
        container = Container(self.context, **utils.get_test_container())
        mock_get_websocket_url.return_value = "ws://test"
        with mock.patch.object(manager.dbapi,
                               'hold_console_token') as mock_hold:
            answer = self.compute_manager.container_attach(self.context,
                                                           container)
        mock_get_websocket_url.assert_called_once_with(self.context, container)
        mock_save.assert_called_once_with(self.context)
        mock_hold.assert_called_once_with(self.context, container.uuid,
                                          'attach', answer['token'])

    @mock.patch.object(fake_driver, 'get_websocket_url')
    def test_container_attach_failed(self, mock_get_websocket_url):
        container = Container(self.context, **utils.get_test_container())
        mock_get_websocket_url.side_effect = Exception
        self.assertRaises(exception.ZunException,
                          self.compute_manager.container_attach,
                          self.context, container)

    @mock.patch.object(fake_driver, 'resize')
    def test_container_resize(self, mock_resize):
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager.container_resize(
            self.context, container, "100", "100")
        mock_resize.assert_called_once_with(
            self.context, container, "100", "100")

    @mock.patch.object(fake_driver, 'resize_at_start')
    @mock.patch.object(fake_driver, 'resize')
    def test_one_without_a_terminal_has_nothing_to_size(self, mock_resize,
                                                        mock_at_start):
        """Asked of the runtime, it is an error there and a 500 here.

        Portainer sizes whatever it attaches to. Kata answers "no tty"
        for a container made without one, and each attach was a 500 and
        some eighty lines of ERROR on the node (production, 2026-12-25).
        runc has nothing to do and says so by succeeding.
        """
        for status in (consts.RUNNING, consts.CREATED):
            container = Container(
                self.context,
                **utils.get_test_container(tty=False, status=status))

            self.assertIs(container, self.compute_manager.container_resize(
                self.context, container, "100", "100"))

        mock_resize.assert_not_called()
        mock_at_start.assert_not_called()

    @mock.patch.object(fake_driver, 'resize')
    def test_one_that_may_have_a_terminal_is_still_sized(self, mock_resize):
        """A record from before the field was kept says neither."""
        container = Container(self.context,
                              **utils.get_test_container(tty=None))

        self.compute_manager.container_resize(
            self.context, container, "100", "100")

        mock_resize.assert_called_once_with(
            self.context, container, "100", "100")

    @mock.patch.object(fake_driver, 'resize')
    def test_container_resize_failed(self, mock_resize):
        container = Container(self.context, **utils.get_test_container())
        mock_resize.side_effect = exception.DockerError
        self.assertRaises(exception.DockerError,
                          self.compute_manager.container_resize,
                          self.context, container, "100", "100")

    @mock.patch.object(fake_driver, 'inspect_image')
    @mock.patch.object(Image, 'save')
    @mock.patch.object(fake_driver, 'pull_image')
    def test_image_pull(self, mock_pull, mock_save, mock_inspect):
        image = Image(self.context, **utils.get_test_image())
        ret = {'image': 'repo', 'path': 'out_path', 'driver': 'docker'}
        mock_pull.return_value = ret, True
        mock_inspect.return_value = {'Id': 'fake-id', 'Size': 512,
                                     'RepoTags': ['image1:latest']}
        self.compute_manager._do_image_pull(self.context, image)
        mock_pull.assert_any_call(self.context, image.repo, image.tag,
                                  driver_name='docker')
        mock_save.assert_called_once()
        mock_inspect.assert_called_once_with(image.repo + ":" + image.tag)

    @mock.patch.object(fake_driver, 'load_image')
    @mock.patch.object(fake_driver, 'inspect_image')
    @mock.patch.object(Image, 'save')
    @mock.patch.object(fake_driver, 'pull_image')
    def test_image_pull_not_loaded(self, mock_pull, mock_save,
                                   mock_inspect, mock_load):
        image = Image(self.context, **utils.get_test_image())
        repo_tag = image.repo + ":" + image.tag
        ret = {'image': 'repo', 'path': 'out_path', 'driver': 'docker',
               'tags': ['latest']}
        mock_pull.return_value = ret, False
        mock_inspect.return_value = {'Id': 'fake-id', 'Size': 512,
                                     'RepoTags': ['image1:latest']}
        self.compute_manager._do_image_pull(self.context, image)
        mock_pull.assert_any_call(self.context, image.repo, image.tag,
                                  driver_name='docker')
        mock_save.assert_called_once()
        mock_inspect.assert_called_once_with(repo_tag)
        mock_load.assert_called_once_with(ret['path'])

    @mock.patch.object(fake_driver, 'inspect_image')
    @mock.patch.object(Image, 'save')
    @mock.patch.object(fake_driver, 'pull_image')
    def test_image_pull_tag_is_none(self, mock_pull, mock_save, mock_inspect):
        image = Image(self.context, **utils.get_test_image(tag=None))
        ret = {'image': 'repo', 'path': 'out_path', 'driver': 'docker'}
        mock_pull.return_value = ret, True
        mock_inspect.return_value = {'Id': 'fake-id', 'Size': 512,
                                     'RepoTags': ['image1:latest']}
        self.compute_manager._do_image_pull(self.context, image)
        mock_pull.assert_any_call(self.context, image.repo, None,
                                  driver_name='docker')
        mock_save.assert_called_once()
        mock_inspect.assert_called_once_with(image.repo)

    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'get_logs_url')
    def test_container_logs_url(self, mock_get_url, mock_save):
        mock_get_url.return_value = 'ws://node:2375/v1.44/containers/id/logs'
        container = Container(self.context, **utils.get_test_container())

        with mock.patch.object(manager.dbapi,
                               'hold_console_token') as mock_hold:
            answer = self.compute_manager.container_logs_url(
                self.context, container, True, True)

        mock_get_url.assert_called_once_with(self.context, container,
                                             stdout=True, stderr=True)
        self.assertEqual('ws://node:2375/v1.44/containers/id/logs',
                         container.logs_url)
        self.assertTrue(answer['token'])
        # Added to the row's, not saved over them with this copy of it.
        mock_hold.assert_called_once_with(self.context, container.uuid,
                                          'logs', answer['token'])
        mock_save.assert_called_once_with(self.context)

    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'get_logs_url')
    @mock.patch.object(fake_driver, 'get_websocket_url')
    def test_following_logs_leaves_the_attach_session_alone(
            self, mock_attach_url, mock_logs_url, mock_save):
        """Two sessions at once is ordinary and must stay possible.

        Somebody watching the output while somebody else is attached is a
        thing people do. Were the two to share one slot, whichever started
        second would turn the other's token into a stranger's.
        """
        mock_attach_url.return_value = 'ws://node:2375/attach'
        mock_logs_url.return_value = 'ws://node:2375/logs'
        container = Container(self.context, **utils.get_test_container())

        with mock.patch.object(manager.dbapi,
                               'hold_console_token') as mock_hold:
            attached = self.compute_manager.container_attach(
                self.context, container)
            followed = self.compute_manager.container_logs_url(
                self.context, container, True, True)

        self.assertEqual('ws://node:2375/attach', container.websocket_url)
        self.assertEqual('ws://node:2375/logs', container.logs_url)
        self.assertNotEqual(attached['token'], followed['token'])
        self.assertEqual(
            [mock.call(self.context, container.uuid, 'attach',
                       attached['token']),
             mock.call(self.context, container.uuid, 'logs',
                       followed['token'])],
            mock_hold.call_args_list)

    @mock.patch.object(fake_driver, 'get_logs_url')
    def test_container_logs_url_failed(self, mock_get_url):
        mock_get_url.side_effect = exception.DockerError
        container = Container(self.context, **utils.get_test_container())
        self.assertRaises(exception.DockerError,
                          self.compute_manager.container_logs_url,
                          self.context, container, True, True)

    @mock.patch.object(fake_driver, 'execute_resize')
    def test_container_exec_resize(self, mock_resize):
        self.compute_manager.container_exec_resize(
            self.context, 'fake_exec_id', "100", "100")
        mock_resize.assert_called_once_with('fake_exec_id', "100", "100")

    @mock.patch.object(fake_driver, 'execute_resize')
    def test_container_exec_resize_failed(self, mock_resize):
        mock_resize.side_effect = exception.DockerError
        self.assertRaises(exception.DockerError,
                          self.compute_manager.container_exec_resize,
                          self.context, 'fake_exec_id', "100", "100")

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch.object(fake_driver, 'upload_image_data')
    @mock.patch.object(fake_driver, 'get_image')
    @mock.patch.object(fake_driver, 'commit')
    @mock.patch.object(fake_driver, 'pause')
    @mock.patch.object(fake_driver, 'unpause')
    @mock.patch.object(Container, 'save')
    def test_container_commit(
            self, mock_save, mock_unpause, mock_pause, mock_commit,
            mock_get_image, mock_upload_image_data, mock_action_finish,
            mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container(
            status=consts.PAUSED))
        mock_get_image_response = mock.MagicMock()
        mock_get_image_response.data = StringIO().read()
        mock_get_image.return_value = mock_get_image_response
        mock_upload_image_data.return_value = mock.MagicMock()

        self.compute_manager._do_container_commit(self.context,
                                                  mock_get_image_response,
                                                  container, 'repo', 'tag')
        mock_commit.assert_called_once_with(
            self.context, container, 'repo', 'tag')
        mock_pause.assert_not_called()
        mock_unpause.assert_not_called()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_commit'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch.object(fake_driver, 'upload_image_data')
    @mock.patch.object(fake_driver, 'get_image')
    @mock.patch.object(fake_driver, 'commit')
    @mock.patch.object(fake_driver, 'pause')
    @mock.patch.object(fake_driver, 'unpause')
    @mock.patch.object(Container, 'save')
    def test_container_commit_with_pause(
            self, mock_save, mock_unpause, mock_pause, mock_commit,
            mock_get_image, mock_upload_image_data, mock_action_finish,
            mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_get_image_response = mock.MagicMock()
        mock_get_image_response.data = StringIO().read()
        mock_get_image.return_value = mock_get_image_response
        mock_upload_image_data.return_value = mock.MagicMock()
        mock_unpause.return_value = container
        mock_pause.return_value = container

        self.compute_manager._do_container_commit(self.context,
                                                  mock_get_image_response,
                                                  container, 'repo', 'tag')
        mock_commit.assert_called_once_with(
            self.context, container, 'repo', 'tag')
        mock_pause.assert_called_once_with(self.context, container)
        mock_unpause.assert_called_once_with(self.context, container)
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_commit'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(ContainerAction, 'action_finish')
    @mock.patch.object(fake_driver, 'delete_committed_image')
    @mock.patch.object(fake_driver, 'commit')
    @mock.patch.object(fake_driver, 'pause')
    @mock.patch.object(fake_driver, 'unpause')
    @mock.patch.object(Container, 'save')
    def test_container_commit_failed(self, mock_save, mock_unpause, mock_pause,
                                     mock_commit, mock_delete,
                                     mock_action_finish,
                                     mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        mock_get_image_response = mock.MagicMock()
        mock_get_image_response.data = StringIO().read()
        mock_commit.side_effect = exception.DockerError
        mock_unpause.return_value = container
        mock_pause.return_value = container
        self.assertRaises(exception.DockerError,
                          self.compute_manager._do_container_commit,
                          self.context, mock_get_image_response, container,
                          'repo', 'tag')
        self.assertTrue(mock_delete.called)
        mock_commit.assert_called_once_with(
            self.context, container, 'repo', 'tag')
        mock_pause.assert_called_once_with(self.context, container)
        mock_unpause.assert_called_once_with(self.context, container)
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_container_commit'),
            mock_event_finish.call_args[0])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNotNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'network_detach')
    def test_container_network_detach(self, mock_detach, mock_save,
                                      mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager._do_network_detach(self.context, container,
                                                'network')
        mock_detach.assert_called_once_with(self.context, container, mock.ANY)
        mock_save.assert_called_with(self.context)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_network_detach'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(ContainerActionEvent, 'event_start')
    @mock.patch.object(ContainerActionEvent, 'event_finish')
    @mock.patch.object(Container, 'save')
    @mock.patch.object(fake_driver, 'network_attach')
    def test_container_network_attach(self, mock_attach, mock_save,
                                      mock_event_finish, mock_event_start):
        container = Container(self.context, **utils.get_test_container())
        self.compute_manager._do_network_attach(self.context, container,
                                                'network')
        mock_save.assert_called_with(self.context)
        mock_event_start.assert_called_once()
        mock_event_finish.assert_called_once()
        self.assertEqual(
            (self.context, container.uuid, 'compute__do_network_attach'),
            mock_event_finish.call_args[0])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_val'])
        self.assertIsNone(mock_event_finish.call_args[1]['exc_tb'])

    @mock.patch.object(fake_driver, 'is_volume_available')
    @mock.patch.object(manager.Manager, '_fail_container')
    def test_wait_for_volumes_available(self, mock_fail,
                                        mock_is_volume_available):
        mock_is_volume_available.return_value = True, False
        container = Container(self.context, **utils.get_test_container())
        FakeVolumeMapping.container_uuid = container.uuid
        volumes = {container.uuid: [FakeVolumeMapping()]}
        self.compute_manager._wait_for_volumes_available(self.context,
                                                         volumes,
                                                         container)
        mock_is_volume_available.assert_called_once()
        mock_fail.assert_not_called()

    @mock.patch.object(fake_driver, 'delete_volume')
    @mock.patch.object(fake_driver, 'is_volume_available')
    @mock.patch.object(manager.Manager, '_fail_container')
    def test_wait_for_volumes_available_failed(self, mock_fail,
                                               mock_is_volume_available,
                                               mock_delete_volume):
        mock_is_volume_available.return_value = False, True
        container = Container(self.context, **utils.get_test_container())
        FakeVolumeMapping.container_uuid = container.uuid
        volume = FakeVolumeMapping()
        volume.auto_remove = True
        volumes = {container.uuid: [volume]}
        self.assertRaises(exception.Conflict,
                          self.compute_manager._wait_for_volumes_available,
                          self.context, volumes, container, timeout=2)
        self.assertTrue(mock_is_volume_available.called)
        self.assertTrue(mock_fail.called)
        self.assertTrue(mock_delete_volume.called)

    @mock.patch.object(fake_driver, 'create_network')
    def test_network_create(self, mock_create):
        network = ZunNetwork(self.context, **utils.get_test_network())
        ret = ({'Id': '0eeftestnetwork'})
        mock_create.return_value = ret
        self.compute_manager.network_create(self.context, network)
        mock_create.assert_any_call(self.context, network)

    @mock.patch.object(fake_driver, 'delete_network')
    def test_network_delete(self, mock_delete):
        network = ZunNetwork(self.context, **utils.get_test_network())
        self.compute_manager.network_delete(self.context, network)
        mock_delete.assert_any_call(self.context, network)


class TestResourceTrackerOnce(base.TestCase):

    @mock.patch.object(manager.compute_node_tracker, 'ComputeNodeTracker')
    def test_concurrent_first_callers_share_one_tracker(self, tracker_cls):
        # Building it is not atomic on native threads; it must still be
        # built once.
        gate = threading.Barrier(8)

        def slow_build(*args):
            time.sleep(0.05)
            return mock.Mock()
        tracker_cls.side_effect = slow_build
        mgr = manager.Manager.__new__(manager.Manager)
        mgr._resource_tracker = None
        mgr._resource_tracker_lock = threading.Lock()
        mgr.host = mgr.driver = mgr.capsule_driver = mgr.reportclient = None
        got = []

        def get():
            gate.wait(5)
            got.append(mgr._get_resource_tracker())
        threads = [threading.Thread(target=get) for _ in range(8)]
        [t.start() for t in threads]
        [t.join(10) for t in threads]

        self.assertEqual(1, tracker_cls.call_count)
        self.assertEqual(8, len(got))
        self.assertTrue(all(t is got[0] for t in got))
