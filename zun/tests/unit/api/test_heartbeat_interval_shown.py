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

"""How often the hosts of the listed capsules say they are up.

One who reads host_status waits before it takes a silent host for a failed
one, and how long depends on how often a host speaks. That was a number
written into the reader, right for one deployment and wrong for the next.
Each zun-compute now records the interval it runs with, and the listing
says the longest among the hosts of what it lists.
"""

import datetime
from unittest import mock

import fixtures
from oslo_utils import timeutils

import zun.conf
from zun.common import consts
from zun.common import context as zun_context
from zun.db import api as dbapi
from zun import objects
from zun.servicegroup import zun_service_periodic as periodic
from zun.tests.unit.api import base as api_base
from zun.tests.unit.db import base
from zun.tests.unit.db import utils

CONF = zun.conf.CONF
FIELD = 'host_heartbeat_interval'


class TestAHostRecordsItsInterval(base.DbTestCase):

    def _beat(self, host='node-1'):
        tasks = periodic.ZunServicePeriodicTasks(CONF, 'zun-compute')
        tasks.host = host
        tasks._report(self.context)
        return objects.ZunService.get_by_host_and_binary(
            self.context, host, 'zun-compute')

    def test_with_its_first_heartbeat(self):
        self.assertEqual(60, self._beat().heartbeat_interval)

    def test_the_one_it_runs_with(self):
        CONF.set_override('service_heartbeat_interval', 20)
        self.assertEqual(20, self._beat().heartbeat_interval)

    def test_one_started_before_this_has_none_until_it_beats(self):
        utils.create_test_zun_service(host='node-1', binary='zun-compute')
        ref = objects.ZunService.get_by_host_and_binary(
            self.context, 'node-1', 'zun-compute')
        self.assertIsNone(ref.heartbeat_interval)
        self.assertEqual(60, self._beat().heartbeat_interval)


class TestTheListingSaysTheLongest(api_base.FunctionalTest):

    def setUp(self):
        super(TestTheListingSaysTheLongest, self).setUp()
        self.ctx = zun_context.get_admin_context(all_projects=True)
        self.number = 0

    def _host(self, host, interval, silent=False):
        seen = timeutils.utcnow()
        if silent:
            seen -= datetime.timedelta(hours=1)
        utils.create_test_zun_service(
            host=host, binary='zun-compute', last_seen_up=seen,
            heartbeat_interval=interval)

    def _capsule(self, host):
        self.number += 1
        utils.create_test_container(
            context=self.ctx, name='capsule-%d' % self.number, host=host,
            uuid='4cc4a3ed-d1a2-4bd5-a3c5-0000000001%02d' % self.number,
            container_type=consts.TYPE_CAPSULE,
            project_id=self.context.project_id,
            user_id=self.context.user_id)

    def _listed(self, query=''):
        return self.get_json('/capsules' + query)

    def test_the_longest_of_the_hosts_listed(self):
        self._host('node-1', 20)
        self._host('node-2', 60)
        self._capsule('node-1')
        self._capsule('node-2')
        self.assertEqual(60, self._listed()[FIELD])

    def test_a_host_with_nothing_listed_does_not_count(self):
        self._host('node-1', 20)
        self._host('node-2', 60)
        self._capsule('node-1')
        self.assertEqual(20, self._listed()[FIELD])

    def test_of_this_page_only(self):
        self._host('node-1', 20)
        self._host('node-2', 60)
        self._capsule('node-1')
        self._capsule('node-2')
        pages = [self._listed('?limit=1&sort_key=name&sort_dir=asc')]
        pages.append(self._listed(
            '?limit=1&sort_key=name&sort_dir=asc&marker=%s'
            % pages[0]['capsules'][0]['uuid']))
        self.assertEqual([20, 60], [page[FIELD] for page in pages])

    def test_a_silent_host_keeps_what_it_last_recorded(self):
        self._host('node-1', 20, silent=True)
        self._capsule('node-1')
        listed = self._listed()
        self.assertEqual('UNKNOWN', listed['capsules'][0]['host_status'])
        self.assertEqual(20, listed[FIELD])

    def test_left_out_while_one_of_the_hosts_has_recorded_none(self):
        """Too short a wait is the dangerous side: say nothing instead."""
        self._host('node-1', 20)
        self._host('node-2', None)
        self._capsule('node-1')
        self._capsule('node-2')
        self.assertNotIn(FIELD, self._listed())

    def test_left_out_for_a_host_that_has_no_service(self):
        self._host('node-1', 20)
        self._capsule('node-1')
        self._capsule('node-gone')
        self.assertNotIn(FIELD, self._listed())

    def test_a_capsule_on_no_host_yet_changes_nothing(self):
        self._host('node-1', 20)
        self._capsule('node-1')
        self._capsule(None)
        self.assertEqual(20, self._listed()[FIELD])

    def test_left_out_where_nothing_listed_is_on_a_host(self):
        self._capsule(None)
        self.assertNotIn(FIELD, self._listed())
        self.assertEqual(1, len(self._listed()['capsules']))

    def test_with_the_one_question_the_statuses_take(self):
        self._host('node-1', 20)
        self._capsule('node-1')
        real = dbapi.list_zun_services_by_hosts
        with mock.patch.object(dbapi, 'list_zun_services_by_hosts',
                               side_effect=real) as asked:
            self._listed()
        self.assertEqual(1, asked.call_count)

    def test_kept_from_who_may_not_see_the_status_of_hosts(self):
        self._host('node-1', 20)
        self._capsule('node-1')
        real = zun_context.RequestContext.can

        def can(context, action, *args, **kwargs):
            if action.endswith(':host_status'):
                return False
            return real(context, action, *args, **kwargs)

        self.useFixture(fixtures.MockPatchObject(
            zun_context.RequestContext, 'can', can))
        self.assertNotIn(FIELD, self._listed())

    def test_the_version_that_says_it_is_there(self):
        said = self.get_json('/', path_prefix='')
        self.assertEqual('1.90', said['versions'][0]['max_version'])
