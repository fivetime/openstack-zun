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

"""A heartbeat is written and read by one clock, the database's.

It was written by the clock of the host that beat and compared with the
clock of the host that answered. Half a minute between the two is nothing
against a service_down_time of 180 and half of one of 60: a host that
beats in time was said to be silent, or a silent one to be up.
"""

import datetime
from unittest import mock

from oslo_utils import timeutils

from zun.api import servicegroup
from zun.db import api as dbapi
from zun import objects
from zun.tests.unit.db import base
from zun.tests.unit.db import utils

HOUR = datetime.timedelta(hours=1)


class TestOneClock(base.DbTestCase):

    def setUp(self):
        super(TestOneClock, self).setUp()
        servicegroup.forget_the_clock()
        self.addCleanup(servicegroup.forget_the_clock)

    def _ref(self):
        return objects.ZunService.get_by_host_and_binary(
            self.context, 'node-1', 'zun-compute')

    def _is_up(self):
        return servicegroup.ServiceGroup().service_is_up(self._ref())

    def test_written_by_the_database_and_not_by_the_host_that_beats(self):
        utils.create_test_zun_service(host='node-1', binary='zun-compute')
        real = timeutils.utcnow()
        with mock.patch.object(timeutils, 'utcnow',
                               return_value=real + HOUR):
            self._ref().report_state_up()
        written = self._ref().last_seen_up
        self.assertLess(abs((written - real).total_seconds()), 30)

    def test_read_by_the_database_where_the_answering_host_is_ahead(self):
        utils.create_test_zun_service(host='node-1', binary='zun-compute')
        self._ref().report_state_up()
        real = timeutils.utcnow()
        with mock.patch.object(servicegroup.timeutils, 'utcnow',
                               return_value=real + HOUR):
            self.assertTrue(self._is_up())

    def test_and_where_it_is_behind_a_silent_host_is_not_up(self):
        utils.create_test_zun_service(
            host='node-1', binary='zun-compute',
            last_seen_up=timeutils.utcnow() - HOUR / 2)
        real = timeutils.utcnow()
        with mock.patch.object(servicegroup.timeutils, 'utcnow',
                               return_value=real - HOUR):
            self.assertFalse(self._is_up())

    def test_the_database_is_not_asked_for_every_service(self):
        utils.create_test_zun_service(host='node-1', binary='zun-compute')
        self._ref().report_state_up()
        ref = self._ref()
        real = dbapi.get_db_utcnow
        with mock.patch.object(dbapi, 'get_db_utcnow',
                               side_effect=real) as asked:
            for _ in range(5):
                self.assertTrue(
                    servicegroup.ServiceGroup().service_is_up(ref))
        self.assertEqual(1, asked.call_count)

    def test_asked_again_after_a_while(self):
        utils.create_test_zun_service(host='node-1', binary='zun-compute')
        self._ref().report_state_up()
        ref = self._ref()
        real = dbapi.get_db_utcnow
        with mock.patch.object(dbapi, 'get_db_utcnow',
                               side_effect=real) as asked:
            servicegroup.ServiceGroup().service_is_up(ref)
            later = servicegroup.time.monotonic() + \
                servicegroup.CLOCK_READ_EVERY + 1
            with mock.patch.object(servicegroup.time, 'monotonic',
                                   return_value=later):
                servicegroup.ServiceGroup().service_is_up(ref)
        self.assertEqual(2, asked.call_count)

    def test_a_database_that_does_not_answer_leaves_this_hosts_clock(self):
        utils.create_test_zun_service(host='node-1', binary='zun-compute')
        self._ref().report_state_up()
        ref = self._ref()
        with mock.patch.object(dbapi, 'get_db_utcnow',
                               side_effect=Exception('gone')):
            self.assertTrue(servicegroup.ServiceGroup().service_is_up(ref))
