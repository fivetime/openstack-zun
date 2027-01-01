#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
#    implied. See the License for the specific language governing
#    permissions and limitations under the License.

"""A container that did not start still has its volumes.

A start that failed was handled as a create that failed: every volume
of the container disconnected and taken off its record, and one made
for the container deleted. A container that had run for a month lost
what it had written to such a volume to one start that failed, and
mounted none of its volumes when it next started (testbed, 2027-01-01).
docker keeps the volumes of a container until the container is removed.
"""

from unittest import mock

from oslo_utils import uuidutils

from zun.common import exception
from zun.compute import manager
import zun.conf
from zun import objects
from zun.tests.unit.db import base
from zun.tests.unit.db import utils


class _Driver(object):

    #: What is asked of the driver there is asked in a test of its own.
    releases_volumes_of_stopped = False

    def __init__(self):
        self.detached = []
        self.deleted = []

    def start(self, context, container):
        raise exception.DockerError(message='exec: "/d/run": not found')

    def detach_volume(self, context, volmap):
        self.detached.append(volmap.cinder_volume_id)

    def delete_volume(self, context, volmap):
        self.deleted.append(volmap.cinder_volume_id)

    def is_volume_deleted(self, context, volmap):
        return True, False


class AStartThatFailedKeepsTheVolumesTest(base.DbTestCase):

    def setUp(self):
        super().setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        with mock.patch(
                'zun.scheduler.client.report.SchedulerReportClient'):
            self.manager = manager.Manager()
        self.driver = _Driver()
        self.manager.driver = self.driver
        for name in ('_get_driver',):
            p = mock.patch.object(self.manager, name,
                                  return_value=self.driver)
            p.start()
            self.addCleanup(p.stop)
        for target in ('zun.compute.manager.notifications.lifecycle',
                       'zun.compute.manager.Manager._update_task_state',
                       'zun.compute.manager.Manager._collect_removed_soon',
                       'zun.objects.ContainerActionEvent.event_start',
                       'zun.objects.ContainerActionEvent.event_finish'):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)

    def _container(self, **fields):
        container = utils.create_test_container(
            context=self.context, uuid=uuidutils.generate_uuid(),
            host=self.manager.host, status='Stopped', **fields)
        for auto_remove in (False, True):
            volume = utils.create_test_volume(
                context=self.context, uuid=uuidutils.generate_uuid(),
                cinder_volume_id=uuidutils.generate_uuid(),
                volume_provider='cinder', connection_info='{"data": {}}',
                auto_remove=auto_remove,
                project_id=self.context.project_id,
                user_id=self.context.user_id, host=self.manager.host)
            utils.create_test_volume_mapping(
                context=self.context, uuid=uuidutils.generate_uuid(),
                container_uuid=container.uuid, volume_id=volume.id,
                project_id=self.context.project_id,
                user_id=self.context.user_id)
        return objects.Container.get_by_uuid(self.context, container.uuid)

    def _start(self, container):
        self.assertRaises(exception.DockerError,
                          self.manager._do_container_start,
                          self.context, container)

    def test_it_has_what_it_had(self):
        container = self._container()

        self._start(container)

        self.assertEqual([], self.driver.detached)
        self.assertEqual([], self.driver.deleted)
        self.assertEqual(2, len(objects.VolumeMapping.list_by_container(
            self.context, container.uuid)))
        self.assertEqual('Error', objects.Container.get_by_uuid(
            self.context, container.uuid).status)

    def test_but_not_the_devices_another_container_waits_for(self):
        # Production, 2027-01-01: kept attached as well as on record, a
        # volume of a container that would not start could be mounted by
        # no other, for as long as the container was there. Released as
        # those of a stopped container are, and attached at its next
        # start.
        container = self._container()
        with mock.patch.object(
                self.manager, '_release_volumes_of_stopped') as release:
            self._start(container)
        release.assert_called_once_with(self.context, container,
                                        not_started=True)

    def test_one_that_goes_with_its_failure_lets_them_go(self):
        # `docker run --rm`: the record is collected, with nothing
        # coming after that would let the volumes go.
        container = self._container(auto_remove=True)

        self._start(container)

        self.assertEqual(2, len(self.driver.detached))
        self.assertEqual(1, len(self.driver.deleted))
        self.assertEqual([], objects.VolumeMapping.list_by_container(
            self.context, container.uuid))
