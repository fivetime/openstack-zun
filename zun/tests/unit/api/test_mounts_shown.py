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

"""Which volume a container has at which path.

A container was created with its mounts and showed none of them after:
a volume made for it -- one asked for by size alone -- was in the
project's volumes and nothing said which container had it, or where.
"""

from oslo_utils import uuidutils

from zun.common import context as zun_context
from zun.tests.unit.api import base as api_base
from zun.tests.unit.db import utils


class TestAContainerShowsItsMounts(api_base.FunctionalTest):

    def setUp(self):
        super(TestAContainerShowsItsMounts, self).setUp()
        self.ctx = zun_context.get_admin_context(all_projects=True)
        self.container = utils.create_test_container(
            context=self.ctx, uuid=uuidutils.generate_uuid(), host=None,
            name='c1')

    def _mount(self, path, provider='cinder', made_for_it=False,
               read_only=False, of=None, cinder_volume_id='new'):
        if cinder_volume_id == 'new':
            cinder_volume_id = uuidutils.generate_uuid()
        volume = utils.create_test_volume(
            context=self.ctx, uuid=uuidutils.generate_uuid(),
            cinder_volume_id=cinder_volume_id, volume_provider=provider,
            auto_remove=made_for_it)
        utils.create_test_volume_mapping(
            context=self.ctx, uuid=uuidutils.generate_uuid(),
            container_uuid=of or self.container.uuid, volume_id=volume.id,
            container_path=path, read_only=read_only)
        return cinder_volume_id

    def _shown(self):
        return self.get_json('/containers/%s/' % self.container.uuid)

    def test_none_is_an_empty_list(self):
        self.assertEqual([], self._shown()['mounts'])

    def test_the_volume_and_where_it_is(self):
        volume = self._mount('/data')
        self.assertEqual(
            [{'type': 'cinder', 'source': volume, 'destination': '/data',
              'read_only': False, 'auto_remove': False}],
            self._shown()['mounts'])

    def test_one_made_for_it_says_so(self):
        first = self._mount('/a', made_for_it=True)
        second = self._mount('/b', made_for_it=True, read_only=True)
        shown = {m['destination']: m for m in self._shown()['mounts']}
        self.assertEqual(first, shown['/a']['source'])
        self.assertEqual(second, shown['/b']['source'])
        self.assertTrue(shown['/a']['auto_remove'])
        self.assertTrue(shown['/b']['read_only'])

    def test_not_those_of_another_container(self):
        other = utils.create_test_container(
            context=self.ctx, uuid=uuidutils.generate_uuid(), host=None,
            name='c2')
        self._mount('/theirs', of=other.uuid)
        self.assertEqual([], self._shown()['mounts'])

    def test_files_written_into_it_are_not_volumes(self):
        self._mount('/etc/conf', provider='local', cinder_volume_id=None)
        self.assertEqual([], self._shown()['mounts'])

    def test_the_version_that_says_it_is_there(self):
        said = self.get_json('/', path_prefix='')
        self.assertEqual('1.91', said['versions'][0]['max_version'])
