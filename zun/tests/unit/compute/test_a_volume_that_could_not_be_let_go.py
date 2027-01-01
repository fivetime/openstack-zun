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

"""A volume that could not be disconnected stays on record until it is.

A forced delete goes on past a disconnect that failed -- the device was
still open, in a virtual machine that had not let its disk go -- and
took the volume's record with it: the volume stayed in use in Cinder and
mapped on the host, with nothing left here that knew of it, for a person
to find and put right.
"""

from unittest import mock

from oslo_utils import uuidutils

from zun.compute import manager
import zun.conf
from zun import objects
from zun.tests.unit.db import base
from zun.tests.unit.db import utils


class _Driver(object):
    """The container driver's detach, failing while the device is held."""

    def __init__(self):
        self.held = True
        self.asked = []
        self.deleted = []

    def delete_volume(self, context, volmap):
        self.deleted.append(volmap.cinder_volume_id)

    def is_volume_deleted(self, context, volmap):
        return True, False

    def detach_volume(self, context, volmap):
        self.asked.append(volmap.uuid)
        if self.held:
            raise RuntimeError('rbd: sysfs write failed: device is busy')


class AVolumeThatCouldNotBeLetGoTest(base.DbTestCase):

    def setUp(self):
        super().setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        with mock.patch(
                'zun.scheduler.client.report.SchedulerReportClient'):
            self.manager = manager.Manager()
        self.driver = _Driver()
        self.manager.driver = self.driver
        self.manager.capsule_driver = self.driver
        p = mock.patch.object(self.manager, '_get_driver',
                              return_value=self.driver)
        p.start()
        self.addCleanup(p.stop)

    def _attached(self, container_uuid, host=None, auto_remove=False):
        volume = utils.create_test_volume(
            context=self.context, uuid=uuidutils.generate_uuid(),
            cinder_volume_id=uuidutils.generate_uuid(),
            volume_provider='cinder', connection_info='{"data": {}}',
            auto_remove=auto_remove,
            project_id=self.context.project_id,
            host=host or self.manager.host)
        utils.create_test_volume_mapping(
            context=self.context, uuid=uuidutils.generate_uuid(),
            volume_id=volume.id, container_uuid=container_uuid,
            project_id=self.context.project_id)
        return objects.VolumeMapping.list_by_container(
            self.context, container_uuid)[0]

    def _records(self, container_uuid):
        return objects.VolumeMapping.list_by_container(
            self.context, container_uuid)

    def test_a_forced_delete_leaves_its_record(self):
        gone = uuidutils.generate_uuid()
        volmap = self._attached(gone)

        self.manager._detach_volume(self.context, mock.Mock(uuid=gone),
                                    volmap, reraise=False)

        self.assertEqual(1, len(self._records(gone)))

    def test_a_delete_that_is_not_forced_fails_and_leaves_it_too(self):
        gone = uuidutils.generate_uuid()
        volmap = self._attached(gone)

        self.assertRaises(RuntimeError, self.manager._detach_volume,
                          self.context, mock.Mock(uuid=gone), volmap)

        self.assertEqual(1, len(self._records(gone)))

    def test_it_is_let_go_once_the_device_is_free(self):
        gone = uuidutils.generate_uuid()
        self._attached(gone)

        self.manager.let_go_of_volumes_left(self.context)
        self.assertEqual(1, len(self._records(gone)))

        self.driver.held = False
        self.manager.let_go_of_volumes_left(self.context)

        self.assertEqual([], self._records(gone))
        self.assertEqual(2, len(self.driver.asked))

    def test_one_made_for_the_container_is_not_deleted_while_held(self):
        gone = uuidutils.generate_uuid()
        self._attached(gone, auto_remove=True)

        self.manager._detach_volumes(self.context, mock.Mock(uuid=gone),
                                     reraise=False)

        self.assertEqual([], self.driver.deleted)
        self.assertEqual(1, len(self._records(gone)))

    def test_one_made_for_the_container_goes_once_it_is_let_go(self):
        gone = uuidutils.generate_uuid()
        volmap = self._attached(gone, auto_remove=True)
        volume = volmap.cinder_volume_id
        self.driver.held = False

        self.manager.let_go_of_volumes_left(self.context)

        self.assertEqual([volume], self.driver.deleted)
        self.assertEqual([], self._records(gone))

    def test_one_the_tenant_brought_is_kept(self):
        gone = uuidutils.generate_uuid()
        self._attached(gone)
        self.driver.held = False

        self.manager.let_go_of_volumes_left(self.context)

        self.assertEqual([], self.driver.deleted)

    def test_one_whose_container_is_here_is_not_touched(self):
        container = utils.create_test_container(
            context=self.context, uuid=uuidutils.generate_uuid(),
            name='c1', container_id='i1', host=self.manager.host)
        self._attached(container.uuid)
        self.driver.held = False

        self.manager.let_go_of_volumes_left(self.context)

        self.assertEqual([], self.driver.asked)
        self.assertEqual(1, len(self._records(container.uuid)))

    def test_one_another_host_attached_is_not_touched(self):
        gone = uuidutils.generate_uuid()
        self._attached(gone, host='another-host')
        self.driver.held = False

        self.manager.let_go_of_volumes_left(self.context)

        self.assertEqual([], self.driver.asked)
        self.assertEqual(1, len(self._records(gone)))

    def test_one_that_was_never_attached_is_not_touched(self):
        gone = uuidutils.generate_uuid()
        volume = utils.create_test_volume(
            context=self.context, uuid=uuidutils.generate_uuid(),
            cinder_volume_id=uuidutils.generate_uuid(),
            volume_provider='cinder', connection_info=None,
            project_id=self.context.project_id, host=self.manager.host)
        utils.create_test_volume_mapping(
            context=self.context, uuid=uuidutils.generate_uuid(),
            volume_id=volume.id, container_uuid=gone,
            project_id=self.context.project_id)
        self.driver.held = False

        self.manager.let_go_of_volumes_left(self.context)

        self.assertEqual([], self.driver.asked)
