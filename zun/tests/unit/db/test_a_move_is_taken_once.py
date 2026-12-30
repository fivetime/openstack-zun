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

"""What is made again on another host is taken from its own first, once.

Two copies of a container with one volume and one address is what a move
must never leave. It is taken in one step with the proof that its host
is off, and only one move of it is under way at a time.
"""

import datetime

from oslo_utils import timeutils
from oslo_utils import uuidutils

from zun.common import consts
from zun.common import exception
from zun.db import api as dbapi
from zun.db.sqlalchemy import api as sqlalchemy_api
from zun.db.sqlalchemy import models
from zun.tests.unit.db import base
from zun.tests.unit.db import utils

HOST = 'node-1'
WAIT = 120


class TestAMoveIsTakenOnce(base.DbTestCase):

    def setUp(self):
        super().setUp()
        utils.create_test_zun_service(host=HOST, binary='zun-compute')
        self.uuid = uuidutils.generate_uuid()
        utils.create_test_container(
            context=self.context, uuid=self.uuid, name='cap', host=HOST,
            container_id='old-sandbox', status=consts.RUNNING,
            container_type=consts.TYPE_CAPSULE)

    def _fence(self, ago=WAIT + 1):
        dbapi.update_zun_service(HOST, 'zun-compute', {'forced_down': True})
        with sqlalchemy_api._session_for_write() as session:
            session.query(models.ZunService).filter_by(host=HOST).update(
                {'fenced_at': timeutils.utcnow() -
                 datetime.timedelta(seconds=ago)})

    def _claim(self, uuid=None):
        return dbapi.claim_move(self.context, uuid or self.uuid, WAIT,
                                {'status': consts.REBUILDING})

    def _row(self):
        return dbapi.get_container_by_uuid(self.context, consts.TYPE_CAPSULE,
                                           self.uuid)

    def test_from_a_host_known_to_be_off(self):
        self._fence()

        move, made = self._claim()

        self.assertTrue(made)
        self.assertEqual('claimed', move['status'])
        self.assertEqual('capsule', move['resource_type'])
        self.assertEqual(HOST, move['source_host'])
        self.assertEqual('old-sandbox', move['source_container_id'])
        self.assertIsNone(move['dest_host'])
        row = self._row()
        self.assertIsNone(row.container_id)
        self.assertEqual(consts.REBUILDING, row.status)
        self.assertEqual(HOST, row.host)
        self.assertEqual({HOST: 1}, dbapi.moves_to_clean(self.context, [HOST]))

    def test_taken_it_is_no_longer_its_hosts_until_the_move_ends(self):
        self._fence()
        move, _made = self._claim()

        self.assertEqual({self.uuid}, dbapi.taken_from(self.context, HOST))
        self.assertEqual(set(),
                         dbapi.taken_from(self.context, HOST, ['other']))
        self.assertEqual(set(), dbapi.taken_from(self.context, 'node-2'))
        dbapi.update_move(self.context, move['uuid'], {'status': 'abandoned'})
        self.assertEqual(set(), dbapi.taken_from(self.context, HOST))

    def test_not_from_a_host_only_not_heard_from(self):
        self.assertRaises(exception.MoveHostNotFenced, self._claim)
        self.assertEqual('old-sandbox', self._row().container_id)

    def test_not_from_one_heard_from_since(self):
        self._fence()
        dbapi.update_zun_service(HOST, 'zun-compute', {'report_count': 99})
        self.assertRaises(exception.MoveHostNotFenced, self._claim)

    def test_not_before_it_was_silent_for_long_enough(self):
        self._fence(ago=WAIT - 30)
        refused = self.assertRaises(exception.MoveFencedTooRecent,
                                    self._claim)
        self.assertTrue(28 <= refused.retry_after <= 31, refused.retry_after)
        self.assertEqual('move.fenced-too-recent', refused.error_code)
        self.assertEqual('old-sandbox', self._row().container_id)

    def test_asked_again_the_move_under_way_is_the_answer(self):
        self._fence()
        first, _made = self._claim()

        again, made = self._claim()

        self.assertFalse(made)
        self.assertEqual(first['uuid'], again['uuid'])
        self.assertEqual(1, len(dbapi.list_moves(self.context)))

    def test_deleted_while_it_moves_the_move_is_over(self):
        self._fence()
        move, _made = self._claim()

        dbapi.destroy_container(self.context, consts.TYPE_CAPSULE, self.uuid)

        ended = dbapi.get_move(self.context, move['uuid'])
        self.assertEqual('abandoned', ended['status'])
        self.assertEqual('move.deleted', ended['reason'])
        self.assertIsNotNone(ended['finished_at'])
        self.assertEqual(set(), dbapi.taken_from(self.context, HOST))

    def test_ended_it_can_be_taken_again(self):
        self._fence()
        first, _made = self._claim()
        ended = dbapi.update_move(self.context, first['uuid'],
                                  {'status': 'error', 'reason': 'move.x'})
        self.assertIsNotNone(ended['finished_at'])
        self.assertIsNone(dbapi.move_under_way(self.context, self.uuid))

        second, made = self._claim()

        self.assertTrue(made)
        self.assertNotEqual(first['uuid'], second['uuid'])
        self.assertEqual(second['uuid'],
                         dbapi.last_move(self.context, self.uuid)['uuid'])

    def test_what_is_not_there_is_not_found(self):
        self.assertRaises(exception.ContainerNotFound, self._claim,
                          uuidutils.generate_uuid())

    def test_progress_is_written_only_from_where_it_was_left(self):
        self._fence()
        move, _made = self._claim()
        dbapi.update_move(self.context, move['uuid'],
                          {'status': 'scheduling'})

        self.assertIsNone(dbapi.update_move(
            self.context, move['uuid'], {'status': 'releasing'},
            only_from=('claimed',)))
        self.assertEqual('scheduling',
                         dbapi.get_move(self.context, move['uuid'])['status'])

    def test_listed_by_host_and_state_a_page_at_a_time(self):
        self._fence()
        mine, _made = self._claim()
        others = []
        for number in range(3):
            uuid = uuidutils.generate_uuid()
            utils.create_test_container(
                context=self.context, uuid=uuid, name='c%d' % number,
                host=HOST, container_type=consts.TYPE_CAPSULE)
            others.append(self._claim(uuid)[0]['uuid'])
        dbapi.update_move(self.context, others[0], {'status': 'done'})

        under_way = dbapi.list_moves(
            self.context, {'source_host': HOST,
                           'status': ['claimed', 'rebuilding']})
        self.assertEqual({mine['uuid'], others[1], others[2]},
                         {m['uuid'] for m in under_way})
        self.assertEqual(
            [], dbapi.list_moves(self.context, {'source_host': 'node-2'}))
        page = dbapi.list_moves(self.context, limit=2)
        rest = dbapi.list_moves(self.context, marker=page[-1]['uuid'])
        self.assertEqual(4, len({m['uuid'] for m in page + rest}))
        self.assertEqual(2, len(rest))
