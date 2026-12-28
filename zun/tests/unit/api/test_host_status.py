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

import datetime
from unittest import mock

import fixtures
from oslo_utils import timeutils

from zun.api import servicegroup
from zun.common import consts
from zun.common import context as zun_context
from zun.common import policy
from zun.db import api as dbapi
from zun.db.sqlalchemy import api as sqlalchemy_api
from zun.db.sqlalchemy import models
from zun import objects
from zun.tests.unit.api import base as api_base
from zun.tests.unit.db import base
from zun.tests.unit.db import utils

LONG_AGO = datetime.timedelta(hours=1)


class HostStatusCase(base.DbTestCase):

    def _service(self, host='node-1', silent=False, **kwargs):
        kwargs.setdefault('binary', 'zun-compute')
        now = timeutils.utcnow()
        utils.create_test_zun_service(
            host=host, last_seen_up=now - LONG_AGO if silent else now,
            **kwargs)
        return self._ref(host)

    def _ref(self, host='node-1'):
        return objects.ZunService.get_by_host_and_binary(
            self.context, host, 'zun-compute')

    def _status(self, host='node-1'):
        return servicegroup.host_statuses(self.context, [host])[host]


class TestWhatAHostIsSaidToBe(HostStatusCase):
    """nova's words for it, so that one reader can read both."""

    def test_up(self):
        self._service()
        self.assertEqual('UP', self._status())

    def test_not_heard_from_is_unknown(self):
        self._service(silent=True)
        self.assertEqual('UNKNOWN', self._status())

    def test_disabled_is_maintenance(self):
        self._service(disabled=True)
        self.assertEqual('MAINTENANCE', self._status())

    def test_disabled_and_not_heard_from_is_unknown(self):
        # nova says MAINTENANCE here, and hides that the host is gone.
        self._service(disabled=True, silent=True)
        self.assertEqual('UNKNOWN', self._status())

    def test_no_host_and_no_service(self):
        self.assertEqual({'node-9': ''},
                         servicegroup.host_statuses(
                             self.context, [None, '', 'node-9']))

    def test_another_service_of_the_host_does_not_speak_for_it(self):
        self._service(binary='zun-other')
        self.assertEqual('', self._status())

    def test_nothing_is_asked_for_what_is_on_no_host(self):
        with mock.patch.object(dbapi, 'list_zun_services_by_hosts') as asked:
            servicegroup.host_statuses(self.context, [None])
        asked.assert_not_called()


class TestDownIsAProof(HostStatusCase):
    """DOWN: somebody has said the host is off, and it was silent since."""

    def _force(self, down, ago=121):
        """Force it down, or not, and let some seconds go by."""
        self._ref().update(self.context, {'forced_down': down})
        self._let_go_by(ago)

    def _let_go_by(self, seconds):
        with sqlalchemy_api._session_for_write() as session:
            for row in session.query(models.ZunService):
                if row.fenced_at is not None:
                    row.fenced_at -= datetime.timedelta(seconds=seconds)

    def test_forced_down(self):
        self._service(silent=True)
        self._force(True)
        self.assertEqual('DOWN', self._status())

    def test_not_before_a_heartbeat_would_have_come(self):
        """One forced down by mistake reports within the minute."""
        self._service(silent=True)
        self._force(True, ago=0)
        self.assertEqual('UNKNOWN', self._status())
        self.assertTrue(self._ref().fenced)
        self._let_go_by(115)
        self.assertEqual('UNKNOWN', self._status())
        self._let_go_by(6)
        self.assertEqual('DOWN', self._status())

    def test_how_long_is_for_the_deployment_to_say(self):
        self._service(silent=True)
        self._force(True, ago=200)
        self.config(host_down_after=300)
        self.assertEqual('UNKNOWN', self._status())
        self._let_go_by(101)
        self.assertEqual('DOWN', self._status())

    def test_never_within_a_heartbeat(self):
        self.assertRaises(ValueError, self.config, host_down_after=60)

    def test_said_again_the_wait_goes_on(self):
        # Whoever fences repeats itself; it is still silent since the first.
        self._service(silent=True)
        self._force(True, ago=100)
        self._force(True, ago=30)
        self.assertEqual('DOWN', self._status())

    def test_after_a_heartbeat_the_wait_is_a_new_one(self):
        self._service(silent=True)
        self._force(True, ago=100)
        self._ref().report_state_up()
        self._force(True, ago=30)
        self.assertEqual('UNKNOWN', self._status())

    def test_the_clock_of_this_process_is_not_asked(self):
        self._service(silent=True)
        self._force(True, ago=0)
        ahead = timeutils.utcnow() + datetime.timedelta(minutes=10)
        with mock.patch.object(timeutils, 'utcnow', return_value=ahead):
            self.assertEqual('UNKNOWN', self._status())

    def test_a_heartbeat_ends_it_though_forced_down_stays(self):
        self._service(silent=True)
        self._force(True)
        self._ref().report_state_up()
        self.assertTrue(self._ref().forced_down)
        self.assertEqual('UNKNOWN', self._status())

    def test_said_again_it_holds_again(self):
        self._service(silent=True)
        self._force(True)
        self._ref().report_state_up()
        self._force(True)
        self.assertEqual('DOWN', self._status())

    def test_a_compute_that_kept_its_record_ends_it(self):
        self._service(silent=True)
        kept = self._ref()
        self._force(True)
        kept.report_state_up()
        self.assertEqual('UNKNOWN', self._status())

    def test_released(self):
        self._service(silent=True)
        self._force(True)
        self._force(False)
        self.assertEqual('UNKNOWN', self._status())
        self.assertFalse(self._ref().fenced)

    def test_disabling_changes_nothing_of_it(self):
        self._service(silent=True)
        self._force(True)
        self._ref().update(self.context, {'disabled': True})
        self.assertEqual('DOWN', self._status())


class TestWhereItIsShown(api_base.FunctionalTest):

    def setUp(self):
        super(TestWhereItIsShown, self).setUp()
        self.ctx = zun_context.get_admin_context(all_projects=True)
        project = self.context.project_id
        user = self.context.user_id
        for host, silent in (('node-1', False), ('node-2', True)):
            now = timeutils.utcnow()
            utils.create_test_zun_service(
                host=host, binary='zun-compute',
                last_seen_up=now - LONG_AGO if silent else now)
        for number, host in enumerate(('node-1', 'node-2', 'node-1', None)):
            utils.create_test_container(
                context=self.ctx, uuid=self._uuid(number), name='c%d' % number,
                host=host, project_id=project, user_id=user)
        utils.create_test_container(
            context=self.ctx, uuid=self._uuid(8), name='capsule', host='node-2',
            container_type=consts.TYPE_CAPSULE, project_id=project,
            user_id=user)

    @staticmethod
    def _uuid(number):
        return '4cc4a3ed-d1a2-4bd5-a3c5-0000000000%02d' % number

    def test_in_the_list_with_one_question(self):
        real = dbapi.list_zun_services_by_hosts
        with mock.patch.object(dbapi, 'list_zun_services_by_hosts',
                               side_effect=real) as asked:
            said = self.get_json('/containers')['containers']
        self.assertEqual(
            {'c0': 'UP', 'c1': 'UNKNOWN', 'c2': 'UP', 'c3': ''},
            {c['name']: c['host_status'] for c in said})
        self.assertEqual(1, asked.call_count)

    def test_of_one(self):
        self.assertEqual('UNKNOWN', self.get_json(
            '/containers/%s' % self._uuid(1))['host_status'])

    def test_of_capsules(self):
        self.assertEqual(['UNKNOWN'], [
            c['host_status'] for c in self.get_json('/capsules')['capsules']])
        self.assertEqual('UNKNOWN', self.get_json(
            '/capsules/%s' % self._uuid(8))['host_status'])

    def test_kept_from_who_may_not_see_it_and_not_looked_up(self):
        real = zun_context.RequestContext.can

        def can(context, action, *args, **kwargs):
            if action.endswith(':host_status'):
                return False
            return real(context, action, *args, **kwargs)

        self.useFixture(fixtures.MockPatchObject(
            zun_context.RequestContext, 'can', can))
        with mock.patch.object(dbapi, 'list_zun_services_by_hosts') as asked:
            for path in ('/containers', '/containers/%s' % self._uuid(1)):
                said = self.get_json(path)
                self.assertNotIn('host_status',
                                 said.get('containers', [said])[0])
            self.assertNotIn('host_status',
                             self.get_json('/capsules')['capsules'][0])
        asked.assert_not_called()

    def test_the_services_say_whether_it_is_fenced(self):
        with mock.patch.object(policy, 'enforce', return_value=True):
            said = self.get_json('/services')['services']
        self.assertEqual({(False, None)},
                         {(s['fenced'], s['fenced_at']) for s in said})
        for host in {s['host'] for s in said}:
            objects.ZunService.get_by_host_and_binary(
                self.context, host, 'zun-compute').update(
                    self.context, {'forced_down': True})
        with mock.patch.object(policy, 'enforce', return_value=True):
            said = self.get_json('/services')['services']
        self.assertEqual({True}, {s['fenced'] for s in said})
        self.assertIsNotNone(said[0]['fenced_at'])
