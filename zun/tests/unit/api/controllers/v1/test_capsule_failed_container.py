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

from unittest.mock import patch

from oslo_serialization import jsonutils as json

from zun import objects
from zun.tests.unit.api import base as api_base

V = {'OpenStack-API-Version': 'container 1.88'}


@patch('zun.compute.api.API.container_create')
@patch('zun.network.neutron.NeutronAPI.get_available_network')
class TestACapsuleShowsTheContainerItFailedOn(api_base.FunctionalTest):
    """Shown by the name the template gave it, which Zun keeps for that.

    The members of a capsule are named by Zun, one name of each on a host,
    and what the template called them was dropped.
    """

    def _post(self, containers, init=None, headers=V):
        spec = {'containers': containers}
        if init:
            spec['initContainers'] = init
        body = {'template': {'kind': 'capsule', 'metadata': {'name': 'c'},
                             'spec': spec}}
        return self.post('/v1/capsules/', params=json.dumps(body),
                         headers=headers, content_type='application/json')

    def _capsule(self, made):
        return objects.Capsule.get_by_uuid(self.context, made.json['uuid'])

    def test_what_the_template_called_each_is_kept(
            self, mock_network, mock_create):
        made = self._post([{'image': 'test', 'name': 'web'},
                           {'image': 'test'}],
                          init=[{'image': 'test', 'name': 'migrate'}])

        capsule = self._capsule(made)
        self.assertEqual(['web', None],
                         [m.given_name for m in capsule.containers])
        self.assertEqual(['migrate'],
                         [m.given_name for m in capsule.init_containers])
        # Zun's own names are as they were.
        for member in list(capsule.containers) + list(
                capsule.init_containers):
            self.assertTrue(member.name.startswith('capsule-c-'))

    def test_one_that_failed_on_none_shows_none(
            self, mock_network, mock_create):
        made = self._post([{'image': 'test', 'name': 'web'}])

        self.assertIsNone(made.json['failed_container'])

    def test_it_is_shown_alone_and_in_a_listing(
            self, mock_network, mock_create):
        made = self._post([{'image': 'test', 'name': 'web'}])
        capsule = self._capsule(made)
        capsule.failed_container = 'web'
        capsule.save(self.context)

        shown = self.get('/v1/capsules/' + made.json['uuid'], headers=V)
        self.assertEqual('web', shown.json['failed_container'])
        listed = self.get('/v1/capsules/', headers=V)
        self.assertEqual(['web'], [c['failed_container']
                                   for c in listed.json['capsules']])
