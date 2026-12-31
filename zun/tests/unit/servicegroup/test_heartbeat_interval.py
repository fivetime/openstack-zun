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

from unittest import mock

import zun.conf
from zun.servicegroup import zun_service_periodic as periodic
from zun.tests import base

CONF = zun.conf.CONF


class TestHowOftenAServiceSaysItIsUp(base.TestCase):
    """A host that went silent is noticed no sooner than its heartbeat."""

    def _tasks(self):
        tasks = periodic.ZunServicePeriodicTasks(CONF, 'zun-compute')
        patcher = mock.patch.object(tasks, '_report')
        self.report = patcher.start()
        self.addCleanup(patcher.stop)
        return tasks

    def test_once_a_minute_where_nothing_is_said(self):
        self.assertEqual(60, CONF.service_heartbeat_interval)
        tasks = self._tasks()

        idle = tasks.run_periodic_tasks(None)

        self.assertEqual(1, self.report.call_count)
        self.assertGreater(idle, 50)

    def test_as_often_as_it_is_told_to(self):
        CONF.set_override('service_heartbeat_interval', 20)
        tasks = self._tasks()

        idle = tasks.run_periodic_tasks(None)
        self.assertLessEqual(idle, 20)
        self.assertGreater(idle, 15)

        later = periodic.periodic_task.now() + 21
        with mock.patch.object(periodic.periodic_task, 'now',
                               return_value=later):
            tasks.run_periodic_tasks(None)
        self.assertEqual(2, self.report.call_count)

    def test_one_service_told_so_leaves_the_others_as_they_were(self):
        CONF.set_override('service_heartbeat_interval', 20)
        self._tasks()
        CONF.set_override('service_heartbeat_interval', 60)

        idle = self._tasks().run_periodic_tasks(None)

        self.assertGreater(idle, 50)

    def test_the_timer_wakes_in_time_for_it(self):
        """Not at periodic_interval_max, where that is the longer."""
        CONF.set_override('service_heartbeat_interval', 20)
        group = mock.Mock()
        with mock.patch.object(periodic.ZunServicePeriodicTasks, '_report'):
            periodic.setup(CONF, 'zun-compute', group)

        self.assertEqual(
            20, group.add_dynamic_timer.call_args[1]['periodic_interval_max'])
