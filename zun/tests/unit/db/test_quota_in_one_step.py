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

"""What a project has is counted and added to in one step."""

import datetime

from oslo_utils import timeutils
from oslo_utils import uuidutils

from zun.common import consts
from zun.common import exception
import zun.conf
from zun.db import api as dbapi
from zun.tests.unit.db import base
from zun.tests.unit.db import utils

CONF = zun.conf.CONF
PROJECT = 'p-quota'
LIMITS = {'containers': 3, 'cpu': 4, 'memory': 2048, 'disk': 25}


class QuotaInOneStepTestCase(base.DbTestCase):

    def _create(self, limits=None, **values):
        made = {'uuid': uuidutils.generate_uuid(),
                'name': uuidutils.generate_uuid(),
                'project_id': PROJECT, 'user_id': 'u',
                'container_type': consts.TYPE_CONTAINER,
                'status': consts.CREATING,
                'cpu': 1.0, 'memory': '512', 'disk': 5}
        made.update(values)
        return dbapi.create_container(self.context, made,
                                      quota_limits=limits)

    def _reserve(self, container, cpu=None, memory=None, seconds=60):
        return dbapi.reserve_container_resize(
            self.context, container.uuid, cpu, memory, LIMITS,
            timeutils.utcnow() + datetime.timedelta(seconds=seconds))

    def _refused(self, overs, call, *args, **kwargs):
        exc = self.assertRaises(exception.OverQuota, call, *args, **kwargs)
        self.assertIn(str(overs), str(exc))

    def test_the_one_too_many_is_refused_and_leaves_no_record(self):
        for _ in range(3):
            self._create(LIMITS)
        self._refused(['containers'], self._create, LIMITS)
        self.assertEqual(3, dbapi.count_usage(
            self.context, consts.TYPE_CONTAINER, PROJECT, 'containers')[0])

    def test_each_resource_has_its_limit(self):
        self._create(LIMITS, cpu=3.5, memory='1536', disk=20)
        self._refused(['cpu', 'disk', 'memory'], self._create, LIMITS,
                      cpu=0.6, memory='513', disk=6)
        self._create(LIMITS, cpu=0.5, memory='512', disk=5)

    def test_no_limit(self):
        unlimited = {'containers': -1, 'cpu': None, 'memory': -1}
        for _ in range(5):
            self._create(unlimited, cpu=100.0)

    def test_another_project_and_a_part_of_a_capsule_take_nothing(self):
        # The capsule itself does (test_capsules_within_quota).
        for _ in range(3):
            self._create(project_id='other')
            self._create(container_type=consts.TYPE_CAPSULE_CONTAINER)
        self._create(LIMITS)

    def test_a_disk_nobody_sized_is_counted(self):
        utils.create_test_compute_node(context=self.context,
                                       disk_quota_supported=True)
        CONF.set_override('default_disk', 10)
        self._create(LIMITS, disk=None)
        self._create(LIMITS, disk=0)
        self._refused(['disk'], self._create, LIMITS, disk=None)
        self._create(LIMITS, disk=5)

    def test_a_disk_nobody_sized_where_nodes_give_none(self):
        utils.create_test_compute_node(context=self.context,
                                       disk_quota_supported=False)
        for _ in range(3):
            self._create(LIMITS, disk=None)

    def test_a_resize_is_counted_before_the_record_has_it(self):
        one, two = self._create(LIMITS), self._create(LIMITS)
        held = self._reserve(one, cpu=3.0)
        self._refused(['cpu'], self._reserve, two, cpu=1.5)
        self._refused(['cpu'], self._create, LIMITS, cpu=0.5)
        # The same container again: only what is over the first.
        self._reserve(one, cpu=3.0)
        dbapi.release_container_resize(self.context, held)
        self._refused(['cpu'], self._reserve, two, cpu=1.5)

    def test_a_resize_is_not_counted_twice(self):
        one = self._create(LIMITS)
        self._reserve(one, cpu=3.0)
        dbapi.update_container(self.context, consts.TYPE_CONTAINER,
                               one.uuid, {'cpu': 3.0})
        self._create(LIMITS, cpu=1.0)

    def test_a_resize_that_failed_gives_it_back(self):
        one = self._create(LIMITS)
        held = self._reserve(one, cpu=4.0)
        dbapi.release_container_resize(self.context, held)
        self._create(LIMITS, cpu=3.0)

    def test_a_resize_that_was_lost_gives_it_back(self):
        one = self._create(LIMITS)
        self._reserve(one, cpu=4.0, seconds=-1)
        self._create(LIMITS, cpu=3.0)

    def test_a_container_that_went_takes_its_resize_along(self):
        one = self._create(LIMITS)
        self._reserve(one, cpu=4.0)
        dbapi.destroy_container(self.context, consts.TYPE_CONTAINER,
                                one.uuid)
        self._create(LIMITS, cpu=4.0)

    def test_over_the_limit_it_can_still_be_made_smaller(self):
        one = self._create(cpu=8.0, memory='4096')
        self._reserve(one, cpu=6.0)
        self._reserve(one, memory=4000)
        self._refused(['memory'], self._reserve, one, memory=4097)

    def test_a_quota_is_one_row(self):
        for limit in (3, 5):
            try:
                dbapi.quota_create(self.context, PROJECT, 'disk', limit)
            except exception.QuotaAlreadyExists:
                dbapi.quota_update(self.context, PROJECT, 'disk', limit)
        self.assertEqual(5, dbapi.quota_get(
            self.context, PROJECT, 'disk').hard_limit)
        self.assertEqual(5, dbapi.quota_get_all_by_project(
            self.context, PROJECT)['disk'])
        self.assertRaises(exception.QuotaAlreadyExists, dbapi.quota_create,
                          self.context, PROJECT, 'disk', 7)
