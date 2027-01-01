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

from unittest import mock

from oslo_utils import uuidutils

from zun.api.controllers.v1 import containers
from zun.common import context as zun_context
from zun.common import exception
from zun.db import api as dbapi
from zun import objects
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
        self.assertEqual('1.92', said['versions'][0]['max_version'])


class TestTheListingShowsThemToo(TestAContainerShowsItsMounts):
    """Of every container listed, with one question to the database.

    A client that replaces a container reads the listing for the volumes
    the old one had, by their names, to give them to the new one.
    """

    def _shown(self):
        listed = self.get_json('/containers/')['containers']
        return next(c for c in listed if c['uuid'] == self.container.uuid)

    def test_one_question_for_all_that_are_listed(self):
        for number in range(3):
            other = utils.create_test_container(
                context=self.ctx, uuid=uuidutils.generate_uuid(),
                host=None, name='more-%d' % number)
            self._mount('/d', of=other.uuid)
        real = dbapi.list_volume_mappings_of
        with mock.patch.object(dbapi, 'list_volume_mappings_of',
                               side_effect=real) as asked:
            listed = self.get_json('/containers/')['containers']
        self.assertEqual(1, asked.call_count)
        self.assertEqual(
            [0, 1, 1, 1],
            sorted(len(c['mounts']) for c in listed))

    def test_a_volume_deleted_meanwhile_fails_nobodys_listing(self):
        # Production, 2027-01-01: "Volume 4903 could not be found" to a
        # client that listed containers while another container of the
        # project, and the volume made for it, were being deleted. Each
        # mapping's volume was read by itself, after the mappings.
        self._mount('/data')
        with mock.patch.object(
                objects.Volume, 'get_by_id',
                side_effect=exception.VolumeNotFound(volume=4903)):
            self.assertEqual(1, len(self._shown()['mounts']))

    def test_a_listing_of_chosen_fields_has_none(self):
        listed = self.get_json(
            '/containers/?fields=uuid,name',
            headers={'OpenStack-API-Version': 'container 1.92'})['containers']
        self.assertNotIn('mounts', listed[0])


class TestAVolumeMadeForOneIsHandedToTheNext(api_base.FunctionalTest):
    """A container made with the volume that was made for another.

    What a client does that replaces a container and keeps its data: the
    new one is created with the old one's volume, the old one is deleted,
    the new one is started. The volume went with the old container then,
    or, kept, would have been nobody's. It stays one made for a
    container: the new one's, deleted with it.
    """

    def setUp(self):
        super(TestAVolumeMadeForOneIsHandedToTheNext, self).setUp()
        self.ctx = zun_context.get_admin_context(all_projects=True)
        self.old = utils.create_test_container(
            context=self.ctx, uuid=uuidutils.generate_uuid(), host=None,
            name='old')
        self.new = utils.create_test_container(
            context=self.ctx, uuid=uuidutils.generate_uuid(), host=None,
            name='new')

    def _held_by_the_old(self, made_for_it):
        cinder_volume_id = uuidutils.generate_uuid()
        volume = utils.create_test_volume(
            context=self.ctx, uuid=uuidutils.generate_uuid(),
            cinder_volume_id=cinder_volume_id, volume_provider='cinder',
            auto_remove=made_for_it)
        utils.create_test_volume_mapping(
            context=self.ctx, uuid=uuidutils.generate_uuid(),
            container_uuid=self.old.uuid, volume_id=volume.id,
            container_path='/data')
        return cinder_volume_id

    def _asked_for(self, cinder_volume_id):
        cinder = mock.Mock()
        cinder.search_volume.return_value = mock.Mock(id=cinder_volume_id)
        controller = containers.ContainersController()
        with mock.patch.object(containers.api_utils, 'version_check'):
            asked = controller._build_requested_volumes_into(
                self.ctx, self.new,
                [{'source': cinder_volume_id, 'destination': '/data',
                  'attach_at_start': True}], cinder, [])
        volmap, = asked[self.new.uuid]
        return objects.Volume.get_by_id(self.ctx, volmap.volume_id)

    def test_it_is_the_new_ones_as_it_was_the_old_ones(self):
        volume = self._asked_for(self._held_by_the_old(made_for_it=True))
        self.assertTrue(volume.auto_remove)

    def test_a_volume_of_the_tenants_own_stays_theirs(self):
        volume = self._asked_for(self._held_by_the_old(made_for_it=False))
        self.assertFalse(volume.auto_remove)

    def test_one_nobody_has_stays_the_tenants(self):
        volume = self._asked_for(uuidutils.generate_uuid())
        self.assertFalse(volume.auto_remove)

    def test_asked_without_reading_each_volume_by_itself(self):
        cinder_volume_id = self._held_by_the_old(made_for_it=True)
        with mock.patch.object(
                objects.Volume, 'get_by_id',
                side_effect=exception.VolumeNotFound(volume=4903)):
            self.assertTrue(containers._made_for_a_container(
                self.ctx, cinder_volume_id))
