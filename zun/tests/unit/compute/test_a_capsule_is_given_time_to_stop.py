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

"""How long a capsule that is deleted is given, and where the wait is.

What its template asked for, or what the delete says instead, and never
more than this node allows. The wait is as long as a tenant chose, so it
is not in the pool every other operation of the node shares.
"""

from unittest import mock

from zun.compute import manager
import zun.conf
from zun.objects.container import Capsule
from zun.tests import base
from zun.tests.unit.db import utils


class TestACapsuleIsGivenTimeToStop(base.TestCase):

    def setUp(self):
        super().setUp()
        p = mock.patch('zun.scheduler.client.report.SchedulerReportClient')
        p.start()
        self.addCleanup(p.stop)
        zun.conf.CONF.set_override('container_driver', 'fake')
        zun.conf.CONF.set_override('capsule_driver', 'fake')
        self.manager = manager.Manager()
        self.manager.capsule_driver = mock.Mock()
        self.capsule = Capsule(self.context, **utils.get_test_container())
        self.capsule.grace_period = None
        self.given = []

    def _delete(self, **kw):
        def deleted(ctx, capsule, force, grace=None):
            self.given.append(grace)
            return None, {}

        with mock.patch.object(manager.utils, 'spawn_n',
                               side_effect=lambda f: f()) as pool, \
                mock.patch.object(manager.utils, 'spawn_worker',
                                  side_effect=lambda f: f()) as own, \
                mock.patch.object(self.manager, '_caught_up',
                                  return_value=True), \
                mock.patch.object(self.manager, '_fresh_record',
                                  return_value=None), \
                mock.patch.object(self.manager, '_do_container_delete',
                                  side_effect=deleted), \
                mock.patch.object(manager.notifications, 'held'), \
                mock.patch.object(manager.notifications, 'notify'):
            self.manager.container_delete(self.context, self.capsule, **kw)
        return pool, own

    def test_one_that_asked_for_none_is_stopped_as_before(self):
        pool, own = self._delete()

        self.assertEqual([None], self.given)
        pool.assert_called_once()
        own.assert_not_called()
        self.manager.capsule_driver.hurry_stop.assert_not_called()

    def test_it_is_given_what_its_template_asked_for(self):
        self.capsule.grace_period = 45

        self._delete()

        self.assertEqual([45], self.given)

    def test_what_the_delete_says_goes_before_the_template(self):
        self.capsule.grace_period = 45

        self._delete(grace_period=5)
        self._delete(grace_period=0)

        self.assertEqual([5, 0], self.given)

    def test_never_more_than_this_node_allows(self):
        zun.conf.CONF.set_override('capsule_grace_period_max', 60,
                                   group='compute')
        self.capsule.grace_period = 7200

        self._delete()
        self._delete(grace_period=900)

        self.assertEqual([60, 60], self.given)

    def test_forced_it_is_given_none(self):
        self.capsule.grace_period = 45

        self._delete(force=True, grace_period=5)

        self.assertEqual([None], self.given)
        self.manager.capsule_driver.hurry_stop.assert_not_called()

    def test_the_wait_is_not_in_the_pool_the_node_shares(self):
        self.capsule.grace_period = 45

        pool, own = self._delete()

        own.assert_called_once()
        pool.assert_not_called()

    def test_one_already_being_stopped_is_told_at_once(self):
        """Before the second delete queues behind the first."""
        self.capsule.grace_period = 300
        order = []
        self.manager.capsule_driver.hurry_stop.side_effect = (
            lambda uuid, grace: order.append(('hurry', uuid, grace)))

        with mock.patch.object(manager.utils, 'spawn_worker',
                               side_effect=lambda f: order.append('spawn')):
            self.manager.container_delete(self.context, self.capsule,
                                          grace_period=5)

        self.assertEqual([('hurry', self.capsule.uuid, 5), 'spawn'], order)

    def test_the_time_is_told_before_a_create_is_given_up(self):
        """Given up first, the create would unmake it with no time."""
        self.capsule.grace_period = 300
        order = []
        self.manager.capsule_driver.hurry_stop.side_effect = (
            lambda uuid, grace: order.append('time'))
        self.manager.capsule_driver.abandon_create.side_effect = (
            lambda uuid: order.append('given up'))

        with mock.patch.object(manager.utils, 'spawn_worker'):
            self.manager.container_delete(self.context, self.capsule)

        self.assertEqual(['time', 'given up'], order)

    def test_the_driver_is_given_the_time(self):
        self.capsule.grace_period = 45
        with mock.patch.object(self.manager, '_update_task_state'), \
                mock.patch.object(self.manager, '_last_reading',
                                  return_value=None), \
                mock.patch.object(self.manager,
                                  '_last_readings_of_children',
                                  return_value={}), \
                mock.patch.object(manager.notifications, 'notify'), \
                mock.patch.object(self.manager, '_after_the_delete',
                                  create=True):
            try:
                self.manager._do_container_delete(self.context, self.capsule,
                                                  False, grace=45)
            except Exception:
                # What follows the driver's part is not this test's.
                pass

        self.manager.capsule_driver.delete_capsule.assert_called_once_with(
            self.context, self.capsule, False, grace=45)
