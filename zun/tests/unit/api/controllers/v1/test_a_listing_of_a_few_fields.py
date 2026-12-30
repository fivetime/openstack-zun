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

"""One who asks what exists is told that much, at that cost.

A collector lists every container and capsule there is to learn which
have gone. A listing shows each in full: every column of its row, and
for a capsule a query more for its containers, so a thousand capsules
were a thousand and one queries and a couple of megabytes to say three
things of each. With `fields` the row's own columns asked for are read,
in one query a page, and nothing else is.
"""

from unittest import mock

from oslo_utils import uuidutils

from zun.common import consts
from zun.db import api as dbapi
from zun.tests.unit.api import base as api_base
from zun.tests.unit.db import utils

NEW = {'OpenStack-API-Version': 'container 1.82'}


class TestTheRowsColumnsAlone(api_base.FunctionalTest):

    def setUp(self):
        super(TestTheRowsColumnsAlone, self).setUp()
        self.made = [
            utils.create_test_container(
                context=self.context, uuid=uuidutils.generate_uuid(),
                name='c%d' % i, host='node-%d' % (i % 2),
                status='Running')['uuid']
            for i in range(5)]
        self.capsule = utils.create_test_container(
            context=self.context, uuid=uuidutils.generate_uuid(),
            name='cap', host='node-1', status='Stopped',
            container_type=consts.TYPE_CAPSULE)['uuid']

    def test_the_database_is_asked_for_them_and_for_no_more(self):
        rows = dbapi.list_container_fields(
            self.context, consts.TYPE_CONTAINER, ['uuid', 'host'])

        self.assertEqual(sorted(self.made), sorted(r['uuid'] for r in rows))
        self.assertEqual({'uuid', 'host'}, set(rows[0]))

    def test_a_page_follows_the_one_before(self):
        first = dbapi.list_container_fields(
            self.context, consts.TYPE_CONTAINER, ['uuid'], limit=2)
        marker = dbapi.get_container_by_uuid(
            self.context, consts.TYPE_CONTAINER, first[-1]['uuid'])

        rest = dbapi.list_container_fields(
            self.context, consts.TYPE_CONTAINER, ['uuid'], limit=10,
            marker=marker)

        self.assertEqual(self.made, [r['uuid'] for r in first + rest])

    def test_containers_are_listed_with_what_was_asked(self):
        with mock.patch('zun.objects.Container.list') as whole:
            answer = self.get('/v1/containers/?fields=host,status',
                              headers=dict(NEW)).json

        self.assertFalse(whole.called)
        self.assertEqual(sorted(self.made),
                         sorted(c['uuid'] for c in answer['containers']))
        self.assertEqual({'uuid', 'host', 'status'},
                         set(answer['containers'][0]))

    def test_capsules_are_listed_without_a_look_at_their_containers(self):
        with mock.patch('zun.objects.Capsule.list') as whole, \
                mock.patch('zun.objects.CapsuleContainer.list') as inside:
            answer = self.get('/v1/capsules/?fields=uuid,host,status',
                              headers=dict(NEW)).json

        self.assertFalse(whole.called or inside.called)
        self.assertEqual([{'uuid': self.capsule, 'host': 'node-1',
                           'status': 'Stopped'}], answer['capsules'])

    def test_a_filter_still_narrows_it(self):
        answer = self.get('/v1/containers/?fields=name&name=c3',
                          headers=dict(NEW)).json

        self.assertEqual([{'uuid': self.made[3], 'name': 'c3'}],
                         answer['containers'])

    def test_the_next_page_is_asked_for_in_the_same_way(self):
        answer = self.get('/v1/containers/?fields=host&limit=2',
                          headers=dict(NEW)).json

        # The uuid is always among them, and is said so to the next.
        self.assertIn('fields=uuid%2Chost', answer['next'])
        self.assertIn('marker=' + answer['containers'][-1]['uuid'],
                      answer['next'])
        again = self.get(answer['next'].split('localhost')[-1],
                         headers=dict(NEW)).json
        self.assertEqual(self.made[2:4],
                         [c['uuid'] for c in again['containers']])

    def test_a_time_is_said_as_a_listing_says_it(self):
        answer = self.get('/v1/containers/?fields=created_at&limit=1',
                          headers=dict(NEW)).json

        self.assertIsInstance(answer['containers'][0]['created_at'], str)

    def test_what_is_not_a_column_of_its_own_is_refused(self):
        for asked in ('environment', 'uuid,containers', ''):
            for what in ('containers', 'capsules'):
                response = self.get('/v1/%s/?fields=%s' % (what, asked),
                                    headers=dict(NEW), expect_errors=True)
                self.assertEqual(400, response.status_int, (what, asked))

    def test_with_what_needs_the_whole_row_it_is_refused(self):
        for more in ('labels=a', 'size=true'):
            response = self.get('/v1/containers/?fields=uuid&' + more,
                                headers=dict(NEW), expect_errors=True)
            self.assertEqual(400, response.status_int, more)

    def test_a_caller_of_before_is_answered_as_before(self):
        response = self.get('/v1/containers/?fields=uuid',
                            expect_errors=True)

        self.assertEqual(400, response.status_int)
        self.assertIn('Unknown parameters', response.text)

    def test_only_ones_own_without_the_right_to_all(self):
        other = utils.create_test_container(
            context=self.context, uuid=uuidutils.generate_uuid(),
            name='theirs', project_id='another')['uuid']

        answer = self.get('/v1/containers/?fields=uuid',
                          headers=dict(NEW)).json

        self.assertNotIn(other, [c['uuid'] for c in answer['containers']])
