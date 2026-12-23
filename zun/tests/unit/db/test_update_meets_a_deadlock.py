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

"""A write of a container's record that meets a deadlock is made again.

The database ends one of two writes of a row that got in each other's
way and says so; the one ended is to be made again, and oslo.db does
that for a method marked for it. The mark is read off the method the
caller names. The update's was on the one inside it that does the
writing, where nothing reads it: two dozen shows of one container
with a health check, each writing what the check had last said, were
answered 500 by the handful (production, 2026-12-23).
"""

from unittest import mock

from oslo_db import exception as db_exc

from zun.common import consts
from zun.db import api as dbapi
from zun.db.sqlalchemy import api as sqlalchemy_api
from zun.tests.unit.db import base
from zun.tests.unit.db import utils


class TestAnUpdateThatMeetsADeadlock(base.DbTestCase):

    def setUp(self):
        super().setUp()
        self.container = utils.create_test_container(context=self.context)
        # The waits between tries are oslo.db's own, and real.
        patch = mock.patch('time.sleep')
        patch.start()
        self.addCleanup(patch.stop)

    def _deadlocks(self, times):
        write = sqlalchemy_api.Connection._do_update_container
        met = []

        def writing(connection, *args, **kwargs):
            if len(met) < times:
                met.append(1)
                raise db_exc.DBDeadlock()
            return write(connection, *args, **kwargs)
        return mock.patch.object(sqlalchemy_api.Connection,
                                 '_do_update_container', writing), met

    def test_it_is_made_again(self):
        patch, met = self._deadlocks(2)
        with patch:
            row = dbapi.update_container(
                self.context, consts.TYPE_CONTAINER, self.container.id,
                {'status_reason': 'said after the deadlocks'})
        self.assertEqual(2, len(met))
        self.assertEqual('said after the deadlocks', row.status_reason)

    def test_a_write_only_if_unmoved_is_made_again_too(self):
        patch, met = self._deadlocks(1)
        with patch:
            row = dbapi.update_container(
                self.context, consts.TYPE_CONTAINER, self.container.id,
                {'status_reason': 'seen at the runtime'},
                if_sequence=self.container.sequence)
        self.assertEqual(1, len(met))
        self.assertIsNot(True, getattr(row, 'zun_refused', False))
        self.assertEqual('seen at the runtime', row.status_reason)

    def test_every_write_named_from_outside_is_marked(self):
        """The mark is read off the method the caller asks for."""
        for name in ('update_container', 'create_container',
                     'destroy_container', 'hold_console_token',
                     'consume_console_token'):
            method = getattr(sqlalchemy_api.Connection, name)
            self.assertTrue(
                method.__dict__.get('enable_retry_on_deadlock'), name)
