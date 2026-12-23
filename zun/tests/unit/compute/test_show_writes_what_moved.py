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

"""A show writes what the runtime moved, and nothing when it moved nothing.

A field of a record is changed by being set, to whatever: a driver that
finds a running container running sets its status to Running, and the
record then had a change to write. So every show read the record again
and wrote it under the row's lock, the same values over themselves --
two thirds of all the node did for a show, and shows of one container
waiting on each other for the lock. Two dozen `docker logs -f` opened
together were seconds from their first line for it.
"""

import datetime
from unittest import mock

from zun.common import consts
from zun.compute import manager
import zun.conf
from zun.objects.container import Container
from zun.tests import base
from zun.tests.unit.db import utils


class ShowTest(base.TestCase):

    def setUp(self):
        super().setUp()
        p = mock.patch('zun.scheduler.client.report.SchedulerReportClient')
        p.start()
        self.addCleanup(p.stop)
        zun.conf.CONF.set_override('container_driver', 'fake')
        zun.conf.CONF.set_override('capsule_driver', 'fake')
        self.manager = manager.Manager()
        self.container = Container(
            self.context, **utils.get_test_container(
                status=consts.RUNNING, task_state=None,
                status_reason=None))
        # As it comes from the database.
        self.container.obj_reset_changes()
        self.fresh = Container(
            self.context, **utils.get_test_container(
                status=consts.RUNNING, task_state=None))
        p = mock.patch.object(Container, 'get_by_uuid',
                              return_value=self.fresh)
        self.read_again = p.start()
        self.addCleanup(p.stop)

    def _show(self, runtime):
        def looked(ctx, container):
            runtime(container)
            return container
        with mock.patch.object(self.manager.driver, 'show',
                               side_effect=looked), \
                mock.patch.object(Container, 'save') as save:
            shown = self.manager.container_show(self.context,
                                                self.container)
        return shown, save

    def test_found_as_it_was_is_not_written(self):
        def runtime(container):
            container.status = consts.RUNNING
            container.status_reason = None

        shown, save = self._show(runtime)

        save.assert_not_called()
        self.read_again.assert_not_called()
        self.assertEqual(set(), shown.obj_what_changed())
        self.assertEqual(consts.RUNNING, shown.status)

    def test_found_changed_is_written(self):
        def runtime(container):
            container.status = consts.STOPPED

        shown, save = self._show(runtime)

        save.assert_called_once_with(self.context, if_unmoved=True)
        self.assertEqual({'status'}, shown.obj_what_changed())

    def test_only_what_moved_is_written(self):
        def runtime(container):
            container.status = consts.RUNNING
            container.status_reason = 'said by the runtime'

        shown, save = self._show(runtime)

        save.assert_called_once_with(self.context, if_unmoved=True)
        self.assertEqual({'status_reason'}, shown.obj_what_changed())

    def test_what_is_not_a_plain_value_is_written_when_set(self):
        """A dict changed where it is and set again is the same object.

        Telling that from one set to what it was takes a copy of it,
        and copying every field cost more than the write saved: so one
        that is set is written, as all were.
        """
        def runtime(container):
            addresses = container.addresses
            addresses['another'] = [{'addr': '10.0.0.9'}]
            container.addresses = addresses

        shown, save = self._show(runtime)

        save.assert_called_once_with(self.context, if_unmoved=True)
        self.assertEqual({'addresses'}, shown.obj_what_changed())

    def test_a_time_found_as_it_was_is_not_written(self):
        self.container.started_at = datetime.datetime(2026, 12, 23, 9, 0)
        self.container.obj_reset_changes()

        def runtime(container):
            container.started_at = datetime.datetime(2026, 12, 23, 9, 0)

        _shown, save = self._show(runtime)

        save.assert_not_called()

    def test_a_change_it_came_with_is_still_written(self):
        self.container.status_detail = 'set before the look'

        def runtime(container):
            container.status = consts.RUNNING

        shown, save = self._show(runtime)

        save.assert_called_once_with(self.context, if_unmoved=True)
        self.assertEqual({'status_detail'}, shown.obj_what_changed())
