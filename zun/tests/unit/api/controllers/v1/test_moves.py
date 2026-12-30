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

"""Asking for a capsule to be moved, and for what became of the moves.

Whoever asks acts on the answer without reading its words: a move is a
202 and the move's record, a refusal a 409 whose code says which, and
how long to wait where that is known.
"""

import datetime
from unittest import mock

from oslo_utils import timeutils
from oslo_utils import uuidutils

from zun.common import consts
from zun.common import exception
from zun.compute import move as move_module
from zun.db import api as dbapi
from zun.db.sqlalchemy import api as sqlalchemy_api
from zun.db.sqlalchemy import models
from zun import objects
from zun.tests.unit.api import base as api_base
from zun.tests.unit.db import utils

OLD = {'OpenStack-API-Version': 'container 1.84'}
NEW = {'OpenStack-API-Version': 'container 1.85'}
OFF = 'node-1'


class TestMoves(api_base.FunctionalTest):

    def setUp(self):
        super().setUp()
        self.policy.set_rules({'capsule:evacuate': '@',
                               'move:get_all': '@',
                               'capsule:get': '@',
                               'capsule:get_all': '@',
                               'capsule:delete': '@',
                               'container:delete': '@',
                               'container:evacuate': '@'})
        for host in (OFF, 'node-2'):
            utils.create_test_zun_service(host=host, binary='zun-compute')
            utils.create_test_compute_node(
                context=self.context, uuid=uuidutils.generate_uuid(),
                rp_uuid=uuidutils.generate_uuid(), hostname=host)
        self.uuid = self._capsule('cap')
        for name in ('_release', '_hand_over'):
            patch = mock.patch.object(move_module.Mover, name)
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)
        patch = mock.patch.object(move_module.Mover, '_choose',
                                  return_value='node-2')
        self._choose = patch.start()
        self.addCleanup(patch.stop)

    def _capsule(self, name):
        return utils.create_test_container(
            context=self.context, uuid=uuidutils.generate_uuid(), name=name,
            host=OFF, status=consts.RUNNING, runtime=None,
            container_type=consts.TYPE_CAPSULE)['uuid']

    def _off(self, ago=121):
        dbapi.update_zun_service(OFF, 'zun-compute', {'forced_down': True})
        with sqlalchemy_api._session_for_write() as session:
            session.query(models.ZunService).filter_by(host=OFF).update(
                {'fenced_at': timeutils.utcnow() -
                 datetime.timedelta(seconds=ago)})

    def _evacuate(self, uuid=None, method='post', headers=NEW, **kwargs):
        path = '/v1/capsules/%s/evacuate' % (uuid or self.uuid)
        if method == 'post':
            return self.post(path, headers=headers, expect_errors=True,
                             **kwargs)
        return self.delete(path, headers=headers, expect_errors=True)

    def test_a_move_is_accepted_and_answered_with_its_record(self):
        self._off()

        response = self._evacuate()

        self.assertEqual(202, response.status_int)
        move = response.json
        self.assertEqual(self.uuid, move['resource_uuid'])
        self.assertEqual('capsule', move['resource_type'])
        self.assertEqual(OFF, move['source_host'])
        self.assertEqual('node-2', move['dest_host'])
        self.assertEqual('rebuilding', move['status'])
        self.assertFalse(move['source_cleaned'])
        self.assertNotIn('source_container_id', move)
        self.assertNotIn('project_id', move)

    def test_asked_again_the_answer_is_the_same_move(self):
        self._off()
        first = self._evacuate().json

        again = self._evacuate()

        self.assertEqual(202, again.status_int)
        self.assertEqual(first['uuid'], again.json['uuid'])

    def test_a_refusal_says_which_by_its_code(self):
        response = self._evacuate()

        self.assertEqual(409, response.status_int)
        error = response.json['errors'][0]
        self.assertEqual('move.host-not-fenced', error['code'])
        self.assertNotIn('retry_after', error)

    def test_too_soon_says_how_long_to_wait(self):
        self._off(ago=30)

        response = self._evacuate()

        self.assertEqual(409, response.status_int)
        error = response.json['errors'][0]
        self.assertEqual('move.fenced-too-recent', error['code'])
        self.assertTrue(88 <= error['retry_after'] <= 91, error)
        self.assertEqual(str(error['retry_after']),
                         response.headers['Retry-After'])

    def _move_status(self):
        shown = self.get('/v1/capsules/%s' % self.uuid, headers=NEW).json
        listed = self.get('/v1/capsules', headers=NEW).json['capsules']
        self.assertEqual(shown['move_status'],
                         [c for c in listed
                          if c['uuid'] == self.uuid][0]['move_status'])
        return shown['move_status']

    def test_its_owner_reads_how_the_move_goes(self):
        self.assertIsNone(self._move_status())
        self._off()
        self._choose.return_value = None
        move = self._evacuate().json
        self.assertEqual('moving', self._move_status())

        dbapi.update_move(self.context, move['uuid'], {'detail': 'no room'})
        self.assertEqual('waiting', self._move_status())

        dbapi.update_move(self.context, move['uuid'],
                          {'status': 'rebuilding', 'detail': None})
        self.assertEqual('moving', self._move_status())

        dbapi.update_move(self.context, move['uuid'], {'status': 'done'})
        dbapi.update_container(self.context, consts.TYPE_CAPSULE, self.uuid,
                               {'status': consts.RUNNING})
        self.assertIsNone(self._move_status())

    def test_a_move_that_failed_is_read_while_it_is_that_error(self):
        self._off()
        self._choose.return_value = None
        move = self._evacuate().json
        dbapi.update_move(self.context, move['uuid'], {'status': 'abandoned'})
        dbapi.update_container(self.context, consts.TYPE_CAPSULE, self.uuid,
                               {'status': consts.ERROR})
        self.assertEqual('failed', self._move_status())

    def test_one_never_moved_asks_the_records_nothing(self):
        with mock.patch('zun.db.api.last_moves') as asked:
            self.get('/v1/capsules', headers=NEW)
        asked.assert_not_called()

    def _delete_on_a_silent_host(self):
        told = []

        def rpc(rpcapi, context, capsule, *args):
            if capsule.host == OFF:
                raise exception.ContainerHostNotUp(container=capsule.uuid,
                                                   host=OFF)
            told.append(capsule.host)
        with mock.patch('zun.compute.rpcapi.API.container_delete', rpc), \
                mock.patch.object(move_module.Mover, '_a_host_that_is_up',
                                  return_value='node-2'):
            response = self.delete('/v1/capsules/%s' % self.uuid,
                                   expect_errors=True)
        return response, told

    def test_one_on_a_host_known_to_be_off_is_deleted_by_another(self):
        self._off()

        response, told = self._delete_on_a_silent_host()

        self.assertEqual(204, response.status_int)
        self.assertEqual(['node-2'], told)

    def test_one_on_a_host_only_not_heard_from_is_deleted_later(self):
        response, told = self._delete_on_a_silent_host()

        self.assertEqual(409, response.status_int)
        self.assertEqual([], told)
        self.assertIn('Try again later', response.text)

    def _a_container(self, status):
        uuid = uuidutils.generate_uuid()
        utils.create_test_container(
            context=self.context, uuid=uuid, name='one-' + uuid[:6],
            host=OFF, status=status, container_id='old-id',
            container_type=consts.TYPE_CONTAINER)
        return uuid

    def test_a_container_is_moved_and_its_move_given_up_at_its_address(self):
        self._off()
        uuid = self._a_container(consts.RUNNING)
        path = '/v1/containers/%s/evacuate' % uuid
        # What the mover does with it is its own test's; here, that the
        # address reaches it with a container.
        with mock.patch('zun.compute.rpcapi.API.'
                        'container_move_abandon') as told:
            response = self.post(path, headers=NEW, expect_errors=True)
            self.assertEqual(202, response.status_int, response.text)
            self.assertEqual(('container', 'rebuilding', 'node-2'),
                             (response.json['resource_type'],
                              response.json['status'],
                              response.json['dest_host']))
            self._hand_over.assert_called_once()
            response = self.delete(path, headers=NEW, expect_errors=True)
            self.assertEqual(202, response.status_int, response.text)
            self.assertEqual('abandoning', response.json['status'])
            self.assertIsInstance(told.call_args[0][1], objects.Container)

    def test_a_container_is_not_moved_by_its_owner(self):
        self._off()
        self.policy.set_rules({'container:evacuate': '!'})
        uuid = self._a_container(consts.RUNNING)

        response = self.post('/v1/containers/%s/evacuate' % uuid,
                             headers=NEW, expect_errors=True)

        self.assertEqual(403, response.status_int)

    def test_a_container_on_a_host_known_to_be_off_is_deleted(self):
        self._off()
        # One that runs is not deleted without being stopped, and one being
        # created not at all: on a host that is off neither will change.
        for status in (consts.RUNNING, consts.CREATING):
            uuid = self._a_container(status)
            with mock.patch('zun.compute.rpcapi.API.container_delete') as \
                    told, mock.patch('zun.compute.rpcapi.API.container_stop') \
                    as stopped, mock.patch.object(
                        move_module.Mover, '_a_host_that_is_up',
                        return_value='node-2'):
                response = self.delete('/v1/containers/%s' % uuid,
                                       expect_errors=True)
            self.assertEqual(204, response.status_int, status)
            self.assertEqual('node-2', told.call_args[0][1].host)
            stopped.assert_not_called()

    def test_a_running_container_on_a_silent_host_is_refused_as_before(self):
        uuid = self._a_container(consts.RUNNING)

        response = self.delete('/v1/containers/%s' % uuid,
                               expect_errors=True)

        self.assertEqual(409, response.status_int)

    def test_given_up(self):
        self._off()
        self._choose.return_value = None
        self._evacuate()

        with mock.patch.object(move_module.Mover, '_wind_up'):
            response = self._evacuate(method='delete')

        self.assertEqual(202, response.status_int)
        self.assertEqual('abandoning', response.json['status'])

    def test_nothing_to_give_up_is_not_found(self):
        self.assertEqual(404, self._evacuate(method='delete').status_int)

    def test_not_known_before_its_version(self):
        self._off()
        self.assertEqual(404, self._evacuate(headers=OLD).status_int)
        self.assertEqual(404, self.get('/v1/moves', headers=OLD,
                                       expect_errors=True).status_int)
        self.assertEqual([], dbapi.list_moves(self.context))

    def test_only_for_who_is_let(self):
        self.policy.set_rules({'capsule:evacuate': '!',
                               'move:get_all': '!'})
        self._off()
        self.assertEqual(403, self._evacuate().status_int)
        self.assertEqual(403, self.get('/v1/moves', headers=NEW,
                                       expect_errors=True).status_int)

    def test_the_moves_of_a_host_a_page_at_a_time(self):
        self._off()
        moved = [self._evacuate().json['uuid']]
        for number in range(2):
            moved.append(self._evacuate(
                uuid=self._capsule('c%d' % number)).json['uuid'])

        page = self.get('/v1/moves?source_host=%s&limit=2'
                        '&status=rebuilding,done' % OFF, headers=NEW).json

        self.assertEqual(moved[:2], [m['uuid'] for m in page['moves']])
        self.assertIn('marker=%s' % moved[1], page['next'])
        self.assertIn('source_host=%s' % OFF, page['next'])
        self.assertIn('status=rebuilding%2Cdone', page['next'])
        rest = self.get(page['next'].split('/v1/', 1)[1].join(['/v1/', '']),
                        headers=NEW).json
        self.assertEqual(moved[2:], [m['uuid'] for m in rest['moves']])
        self.assertIsNone(rest['next'])

    def test_asked_for_by_what_no_move_is_is_refused(self):
        for query in ('status=moving', 'resource_type=pod', 'host=x',
                      'sort_key=project_id'):
            self.assertEqual(400, self.get(
                '/v1/moves?' + query, headers=NEW,
                expect_errors=True).status_int, query)
