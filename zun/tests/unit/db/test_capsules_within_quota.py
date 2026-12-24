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

"""A capsule takes from its project's quota, with the containers.

A capsule was never counted and its create never asked: a project's
quota held its containers and nothing of what it ran as capsules, which
is all of what a Kubernetes tenant runs (2026-12-24). It counts as one,
with the CPU, memory and disk of the whole of it -- its members are
parts of it and are not counted again. One that has finished and given
back what it held (status_detail 'released') holds nothing, and counts
for nothing.
"""

from oslo_utils import uuidutils

from zun.common import consts
from zun.common import exception
from zun.db import api as dbapi
from zun.tests.unit.db import base

PROJECT = 'p-capsules'
LIMITS = {'containers': 3, 'cpu': 4, 'memory': 2048, 'disk': 25}


class TestCapsulesWithinQuota(base.DbTestCase):

    def _make(self, kind, limits=None, **values):
        made = {'uuid': uuidutils.generate_uuid(),
                'name': uuidutils.generate_uuid(),
                'project_id': PROJECT, 'user_id': 'u',
                'container_type': kind, 'status': consts.CREATING}
        made.update(values)
        return dbapi.create_container(self.context, made,
                                      quota_limits=limits)

    def _capsule(self, limits=None, cpu=1.0, memory=512, disk=5, **values):
        capsule = self._make(consts.TYPE_CAPSULE, limits, **values)
        dbapi.size_capsule_within_quota(
            self.context, capsule.uuid,
            {'cpu': cpu, 'memory': str(memory), 'disk': disk},
            limits if limits is not None else {})
        return capsule

    def _used(self, flag):
        return float(dbapi.count_usage(
            self.context, consts.TYPE_CONTAINER, PROJECT, flag)[0] or 0)

    def test_a_capsule_is_counted_as_one_with_all_it_asked_for(self):
        self._capsule(cpu=1.5, memory=1024, disk=10)

        self.assertEqual(1, self._used('containers'))
        self.assertEqual(1.5, self._used('cpu'))
        self.assertEqual(1024, self._used('memory'))
        self.assertEqual(10, self._used('disk'))

    def test_its_members_are_not_counted_again(self):
        self._capsule()
        self._make(consts.TYPE_CAPSULE_CONTAINER, cpu=1.0, memory='512')
        self._make(consts.TYPE_CAPSULE_INIT_CONTAINER, cpu=1.0,
                   memory='512')

        self.assertEqual(1, self._used('containers'))
        self.assertEqual(1.0, self._used('cpu'))

    def test_the_capsule_too_many_is_refused(self):
        for _ in range(3):
            self._capsule(LIMITS)

        exc = self.assertRaises(exception.OverQuota, self._make,
                                consts.TYPE_CAPSULE, LIMITS)
        self.assertIn("['containers']", str(exc))

    def test_capsules_and_containers_take_from_the_same(self):
        self._capsule(LIMITS)
        self._capsule(LIMITS)
        self._make(consts.TYPE_CONTAINER, LIMITS, cpu=1.0, memory='512',
                   disk=5)

        self.assertRaises(exception.OverQuota, self._make,
                          consts.TYPE_CONTAINER, LIMITS, cpu=0.1,
                          memory='16', disk=1)

    def test_one_that_asks_for_too_much_is_refused_and_takes_nothing(self):
        self._capsule(LIMITS, cpu=3.0, memory=1024, disk=20)
        capsule = self._make(consts.TYPE_CAPSULE, LIMITS)

        exc = self.assertRaises(
            exception.OverQuota, dbapi.size_capsule_within_quota,
            self.context, capsule.uuid,
            {'cpu': 1.5, 'memory': '2048', 'disk': 5}, LIMITS)

        self.assertIn("['cpu', 'memory']", str(exc))
        self.assertEqual(3.0, self._used('cpu'))

    def test_one_that_gave_back_what_it_held_counts_for_nothing(self):
        for _ in range(3):
            self._capsule(LIMITS, cpu=1.3, status=consts.STOPPED,
                          status_detail=consts.CAPSULE_RELEASED)

        self.assertEqual(0, self._used('containers'))
        self.assertEqual(0, self._used('cpu'))
        for _ in range(3):
            self._capsule(LIMITS, cpu=1.3)

    def test_one_that_only_stopped_still_counts(self):
        for _ in range(3):
            self._capsule(LIMITS, status=consts.STOPPED,
                          status_detail='exit:0')

        self.assertRaises(exception.OverQuota, self._make,
                          consts.TYPE_CAPSULE, LIMITS)

    def test_no_limit(self):
        for _ in range(5):
            self._capsule({'containers': -1, 'cpu': None}, cpu=100.0)
