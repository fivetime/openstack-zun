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

from oslo_utils import uuidutils

from zun.common import consts
from zun.db import api as dbapi
from zun.tests.unit.db import base
from zun.tests.unit.db import utils


class TestAPageOfTheLabelled(base.DbTestCase):
    """A page of what carries a label is full unless it is the last.

    Labels are matched after the rows are read. A page that was cut to
    its size before that came back short, and one that is short is taken
    for the last: who empties a host by its labelled containers would
    leave behind those past the first page of all its containers.
    """

    def _make(self, labelled):
        made = []
        for number, has in enumerate(labelled):
            made.append(utils.create_test_container(
                context=self.context, uuid=uuidutils.generate_uuid(),
                name='c%d' % number, host='h',
                labels={'ha': 'True'} if has else {}).uuid)
        return made

    def _page(self, limit, marker=None):
        return dbapi.list_containers(
            self.context, consts.TYPE_CONTAINER,
            filters={'host': 'h', 'labels': ['ha']}, limit=limit,
            marker=marker, sort_key='id', sort_dir='asc')

    def test_a_page_is_filled_from_the_rows_after_it(self):
        made = self._make([True, False, False, False, True, True])
        page = self._page(2)
        self.assertEqual([made[0], made[4]], [c.uuid for c in page])
        # And the next begins where this one ended.
        following = self._page(2, marker=page[-1])
        self.assertEqual([made[5]], [c.uuid for c in following])

    def test_a_page_is_no_longer_than_asked(self):
        made = self._make([True, True, True])
        self.assertEqual(made[:2], [c.uuid for c in self._page(2)])

    def test_without_a_limit_all_are_given(self):
        made = self._make([True, False, True])
        self.assertEqual([made[0], made[2]],
                         [c.uuid for c in self._page(None)])
