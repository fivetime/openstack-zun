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

"""When a host that was taken out may be let back.

A host forced down had its containers made again elsewhere. Back with
power, it still holds the old ones. Who lets it back -- takes forced_down
off -- must know three things, and none of them by a clock: that it is
heard from again (fenced false), that since this start it has removed
everything the records do not put on it (cleaned), and that nothing
moved from it is still on it (moves_to_clean 0).
"""

from unittest import mock

from oslo_db import exception as db_exc
from oslo_utils import uuidutils

from zun.common import exception
from zun.common import rpc_service
from zun.compute import manager
import zun.conf
from zun.db import api as dbapi
from zun.db.sqlalchemy import api as sqlalchemy_api
from zun.db.sqlalchemy import models
from zun import objects
from zun.servicegroup import zun_service_periodic
from zun.tests import base
from zun.tests.unit.api import base as api_base
from zun.tests.unit.db import base as db_base
from zun.tests.unit.db import utils

CONF = zun.conf.CONF
HOST = 'node-1'


def _move(source=HOST, cleaned=False, **kwargs):
    with sqlalchemy_api._session_for_write() as session:
        row = models.ContainerMove(
            uuid=uuidutils.generate_uuid(),
            resource_uuid=kwargs.get('resource', uuidutils.generate_uuid()),
            resource_type='capsule', source_host=source, status='done',
            source_cleaned=cleaned, under_way=kwargs.get('under_way'))
        session.add(row)
        session.flush()
        return row.id


class TestWhatTheRecordsKeep(db_base.DbTestCase):

    def setUp(self):
        super().setUp()
        utils.create_test_zun_service(host=HOST, binary='zun-compute',
                                      cleaned=True)

    def _ref(self):
        return objects.ZunService.get_by_host_and_binary(
            self.context, HOST, 'zun-compute')

    def test_taken_out_it_is_not_clean_whatever_it_said(self):
        dbapi.update_zun_service(HOST, 'zun-compute', {'forced_down': True})
        self.assertFalse(self._ref().cleaned)

    def test_taken_out_again_it_is_not_clean_again(self):
        ref = self._ref()
        ref.update(self.context, {'forced_down': True})
        # Back, and it says it is clean; then it is lost once more.
        ref.report_state_up()
        dbapi.update_zun_service(HOST, 'zun-compute', {'cleaned': True})
        self.assertFalse(self._ref().fenced)

        self._ref().update(self.context, {'forced_down': True})

        again = self._ref()
        self.assertTrue(again.fenced)
        self.assertFalse(again.cleaned)

    def test_taken_out_again_while_silent_the_wait_does_not_start_anew(self):
        # Through the object, as the API does it: said every few seconds
        # by one who watches, the time a move waits for would never pass.
        self._ref().update(self.context, {'forced_down': True})
        since = self._ref().fenced_at

        with mock.patch.object(sqlalchemy_api, '_db_utcnow') as now:
            self._ref().update(self.context, {'forced_down': True})

        now.assert_not_called()
        self.assertEqual(since, self._ref().fenced_at)

    def test_the_first_heartbeat_of_a_start_says_both_at_once(self):
        ref = self._ref()
        ref.update(self.context, {'forced_down': True})
        dbapi.update_zun_service(HOST, 'zun-compute', {'cleaned': True})
        written = []
        real = dbapi.update_zun_service

        def one_update(host, binary, values, **kwargs):
            written.append(dict(values))
            return real(host, binary, values, **kwargs)

        with mock.patch.object(dbapi, 'update_zun_service', one_update):
            self._ref().report_started()

        self.assertEqual(1, len(written))
        self.assertFalse(written[0]['cleaned'])
        self.assertIn('report_count', written[0])
        after = self._ref()
        self.assertFalse(after.fenced)
        self.assertFalse(after.cleaned)

    def test_a_later_heartbeat_leaves_what_it_said(self):
        self._ref().report_state_up()
        self.assertTrue(self._ref().cleaned)

    def test_moves_that_left_something_are_counted_by_host(self):
        _move()
        _move()
        _move(cleaned=True)
        _move(source='node-2')
        self.assertEqual({HOST: 2, 'node-2': 1},
                         dbapi.moves_to_clean(self.context,
                                              [HOST, 'node-2', 'node-3']))

    def test_an_object_has_one_move_under_way(self):
        _move(resource='r', under_way='r')
        self.assertRaises(db_exc.DBDuplicateEntry, _move, resource='r',
                          under_way='r')

    def test_it_is_let_back_when_all_three_hold(self):
        ref = self._ref()
        ref.update(self.context, {'forced_down': True})
        ref.report_started()
        dbapi.update_zun_service(HOST, 'zun-compute', {'cleaned': True})

        self._ref().update(self.context,
                           {'forced_down': False, 'if_cleaned': True})

        self.assertFalse(self._ref().forced_down)

    def _refused(self):
        self.assertRaises(
            exception.HostNotClean, self._ref().update, self.context,
            {'forced_down': False, 'if_cleaned': True})
        self.assertTrue(self._ref().forced_down)

    def test_not_while_it_is_silent(self):
        self._ref().update(self.context, {'forced_down': True})
        dbapi.update_zun_service(HOST, 'zun-compute', {'cleaned': True})
        self._refused()

    def test_not_before_it_says_it_is_clean(self):
        ref = self._ref()
        ref.update(self.context, {'forced_down': True})
        ref.report_started()
        self._refused()

    def test_not_while_a_move_from_it_left_something(self):
        ref = self._ref()
        ref.update(self.context, {'forced_down': True})
        ref.report_started()
        dbapi.update_zun_service(HOST, 'zun-compute', {'cleaned': True})
        _move()
        self._refused()

    def test_without_the_condition_it_is_let_back_as_before(self):
        self._ref().update(self.context, {'forced_down': True})
        self._ref().update(self.context, {'forced_down': False})
        self.assertFalse(self._ref().forced_down)


class TestTheFirstHeartbeat(base.TestCase):

    def test_it_is_written_before_anything_held_is_touched(self):
        order = mock.Mock()
        endpoint = mock.Mock(spec=['know_this_host', 'init_containers',
                                   'run_periodic_tasks'])
        endpoint.init_containers = order.init
        service = mock.Mock(endpoints=[endpoint], binary='zun-compute')
        with mock.patch.object(rpc_service.servicegroup, 'setup',
                               order.setup):
            rpc_service.Service.start(service)
        self.assertEqual(['setup', 'init'],
                         [call[0] for call in order.mock_calls])
        self.assertTrue(order.setup.call_args.kwargs['say_started'])

    def test_one_that_holds_nothing_says_nothing_of_cleanliness(self):
        endpoint = mock.Mock(spec=['run_periodic_tasks'])
        service = mock.Mock(endpoints=[endpoint], binary='zun-api')
        with mock.patch.object(rpc_service.servicegroup, 'setup') as setup:
            rpc_service.Service.start(service)
        self.assertFalse(setup.call_args.kwargs['say_started'])

    def test_it_is_tried_until_it_is_written(self):
        tasks = zun_service_periodic.ZunServicePeriodicTasks(
            CONF, 'zun-compute')
        tasks.FIRST_HEARTBEAT_RETRY = 0
        with mock.patch.object(
                tasks, '_report',
                side_effect=[RuntimeError('no database'), None]) as report:
            tasks.say_started()
        self.assertEqual(2, report.call_count)
        self.assertTrue(report.call_args.kwargs['started'])


class TestWhenItSaysSo(base.TestCase):

    def _manager(self, failed=0):
        mgr = mock.Mock(spec=manager.Manager)
        mgr.host = HOST
        mgr.driver = mock.Mock()
        mgr.driver.reap_orphans.return_value = (1, 0, failed)
        mgr.capsule_driver = mgr.driver
        mgr._say_clean = lambda ctx, moved: manager.Manager._say_clean(
            mgr, ctx, moved)
        return mgr

    def _round(self, mgr, at_start=True):
        with mock.patch.object(dbapi, 'moves_left_on',
                               return_value=[7]) as left, \
                mock.patch.object(dbapi, 'moves_cleaned') as cleaned, \
                mock.patch.object(dbapi, 'update_zun_service') as said:
            manager.Manager._reap_what_is_not_held_here(
                mgr, 'ctx', at_start=at_start)
        return left, cleaned, said

    def test_after_a_round_that_removed_all_it_found(self):
        _left, cleaned, said = self._round(self._manager())
        cleaned.assert_called_once_with('ctx', [7])
        said.assert_called_once_with(HOST, 'zun-compute', {'cleaned': True})

    def test_what_was_moved_is_read_before_the_round(self):
        mgr = self._manager()
        order = mock.Mock()
        mgr.driver.reap_orphans = order.reap
        order.reap.return_value = (0, 0, 0)
        with mock.patch.object(dbapi, 'moves_left_on', order.left), \
                mock.patch.object(dbapi, 'moves_cleaned'), \
                mock.patch.object(dbapi, 'update_zun_service'):
            order.left.return_value = []
            manager.Manager._reap_what_is_not_held_here(mgr, 'ctx')
        self.assertEqual(['left', 'reap'],
                         [call[0] for call in order.mock_calls])

    def test_a_later_round_says_it_too(self):
        _left, _cleaned, said = self._round(self._manager(), at_start=False)
        said.assert_called_once()

    def _silent(self, mgr):
        _left, cleaned, said = self._round(mgr)
        cleaned.assert_not_called()
        said.assert_not_called()

    def test_not_when_something_would_not_go(self):
        self._silent(self._manager(failed=1))

    def test_not_when_the_round_failed(self):
        mgr = self._manager()
        mgr.driver.reap_orphans.side_effect = RuntimeError('no runtime')
        self._silent(mgr)

    def test_not_after_a_rehearsal(self):
        CONF.set_override('reclaim_orphan_containers_dry_run', True,
                          group='compute')
        self._silent(self._manager())

    def test_not_when_switched_off(self):
        CONF.set_override('reclaim_orphan_containers', 'off',
                          group='compute')
        self._silent(self._manager())

    def test_not_when_a_driver_here_was_not_looked_at(self):
        CONF.set_override('reclaim_orphan_containers', 'docker_only',
                          group='compute')
        self._silent(self._manager())

    def test_not_when_the_moves_cannot_be_read(self):
        mgr = self._manager()
        with mock.patch.object(dbapi, 'moves_left_on',
                               side_effect=RuntimeError('no database')), \
                mock.patch.object(dbapi, 'update_zun_service') as said:
            manager.Manager._reap_what_is_not_held_here(mgr, 'ctx')
        said.assert_not_called()
        mgr.driver.reap_orphans.assert_not_called()


class TestWhatIsAskedAndAnswered(api_base.FunctionalTest):

    def setUp(self):
        super().setUp()
        utils.create_test_zun_service(host=HOST, binary='zun-compute')
        self.policy.set_rules({'zun-service:force_down': '@',
                               'zun-service:clear_forced_down': '@',
                               'zun-service:get_all': '@'})

    def _ask(self, expect_errors=False, **params):
        params.update(host=HOST, binary='zun-compute')
        return self.put_json('/services/force_down', params,
                             expect_errors=expect_errors)

    def _shown(self):
        return [s for s in self.get_json('/services')['services']
                if s['host'] == HOST][0]

    def test_a_host_shows_what_is_waited_for(self):
        _move()
        shown = self._shown()
        self.assertFalse(shown['cleaned'])
        self.assertEqual(1, shown['moves_to_clean'])
        self.assertFalse(shown['fenced'])

    def test_taking_out_and_letting_back_are_two_permissions(self):
        self.policy.set_rules({
            'zun-service:force_down': '@',
            'zun-service:clear_forced_down': 'project_id:non_fake'})
        self.assertEqual(200, self._ask(forced_down=True).status_int)
        self.assertEqual(
            403, self._ask(forced_down=False, expect_errors=True).status_int)

        self.policy.set_rules({
            'zun-service:force_down': 'project_id:non_fake',
            'zun-service:clear_forced_down': '@'})
        self.assertEqual(
            403, self._ask(forced_down=True, expect_errors=True).status_int)
        self.assertEqual(200, self._ask(forced_down=False).status_int)

    def test_let_back_if_clean_is_refused_until_it_is(self):
        self._ask(forced_down=True)
        refused = self._ask(forced_down=False, if_cleaned=True,
                            expect_errors=True)
        self.assertEqual(409, refused.status_int)
        self.assertTrue(self._shown()['forced_down'])

        ref = objects.ZunService.get_by_host_and_binary(
            self.context, HOST, 'zun-compute')
        ref.report_started()
        dbapi.update_zun_service(HOST, 'zun-compute', {'cleaned': True})

        self.assertEqual(
            200, self._ask(forced_down=False, if_cleaned=True).status_int)
        self.assertFalse(self._shown()['forced_down'])

    def test_the_condition_goes_with_letting_back_alone(self):
        self.assertEqual(
            400, self._ask(forced_down=True, if_cleaned=True,
                           expect_errors=True).status_int)
