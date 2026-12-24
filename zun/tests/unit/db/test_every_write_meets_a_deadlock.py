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

"""Every write that meets a deadlock is made again, not only a container's.

oslo.db makes a write again for a method marked for it, and reads the
mark off the method the caller names. Seven more had theirs on a method
inside, where nothing reads it. One of them records the digest an image
was found at: four creates of one image in one second wrote one row, the
database ended one of the writes, and that create was answered "the
image could not be pulled" (production, 2026-12-24).
"""

import ast
import inspect
import textwrap
from unittest import mock

from oslo_db import exception as db_exc

from zun.db import api as dbapi
from zun.db.sqlalchemy import api as sqlalchemy_api
from zun.tests.unit.db import base


class TestEveryWriteThatMeetsADeadlock(base.DbTestCase):

    def setUp(self):
        super().setUp()
        patch = mock.patch('time.sleep')
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_digest_of_an_image_is_written_again(self):
        dbapi.set_image_digest(self.context, 'p1', 'amd64', 'busybox',
                               'sha256:' + 'a' * 64)
        write = sqlalchemy_api.Connection._update_image_digest
        met = []

        def writing(connection, *args, **kwargs):
            if not met:
                met.append(1)
                raise db_exc.DBDeadlock()
            return write(connection, *args, **kwargs)

        with mock.patch.object(sqlalchemy_api.Connection,
                               '_update_image_digest', writing):
            dbapi.set_image_digest(self.context, 'p1', 'amd64', 'busybox',
                                   'sha256:' + 'b' * 64)

        self.assertEqual(1, len(met))
        digest, _when = dbapi.get_image_digest(self.context, 'p1', 'amd64',
                                               'busybox')
        self.assertEqual('sha256:' + 'b' * 64, digest)

    def test_every_write_named_from_outside_is_marked(self):
        """Whatever opens a session to write, itself or in what it calls."""
        connection = sqlalchemy_api.Connection
        bodies = {}
        for name, method in vars(connection).items():
            method = getattr(method, '__func__', method)
            if inspect.isfunction(method):
                bodies[name] = ast.parse(
                    textwrap.dedent(inspect.getsource(method)))

        def writes(name, seen=()):
            body = bodies[name]
            if '_session_for_write' in ast.unparse(body):
                return True
            called = {node.func.attr for node in ast.walk(body)
                      if isinstance(node, ast.Call)
                      and isinstance(node.func, ast.Attribute)
                      and isinstance(node.func.value, ast.Name)
                      and node.func.value.id == 'self'}
            return any(writes(other, seen + (name,))
                       for other in called
                       if other in bodies and other not in seen)

        unmarked = sorted(
            name for name in bodies
            if not name.startswith('_') and writes(name)
            and not getattr(connection, name).__dict__.get(
                'enable_retry_on_deadlock'))
        self.assertEqual([], unmarked)
