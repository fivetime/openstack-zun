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

V = {'OpenStack-API-Version': 'container 1.86'}


@patch('zun.compute.api.API.container_create')
@patch('zun.network.neutron.NeutronAPI.get_available_network')
class TestACapsuleIsMadeOnceForAToken(api_base.FunctionalTest):
    """A caller that asks twice with one token gets one capsule.

    Who makes capsules for another system asks again when an answer is
    lost. The token it sends is unique in its project by the database, so
    two requests at the same moment cannot both be let through.
    """

    def _post(self, token='pod-uid-1', name='c', headers=V):
        body = {'template': {
            'kind': 'capsule', 'metadata': {'name': name},
            'spec': {'containers': [{'image': 'test'}]}}}
        if token is not None:
            body['client_token'] = token
        return self.post('/v1/capsules/', params=json.dumps(body),
                         headers=headers, content_type='application/json',
                         expect_errors=True)

    def test_the_token_is_kept_and_shown(self, mock_network, mock_create):
        made = self._post()
        self.assertEqual(202, made.status_int, made.text)
        self.assertEqual('pod-uid-1', made.json['client_token'])
        shown = self.get('/v1/capsules/' + made.json['uuid'], headers=V)
        self.assertEqual('pod-uid-1', shown.json['client_token'])
        listed = self.get('/v1/capsules/', headers=V)
        self.assertEqual(['pod-uid-1'],
                         [c['client_token'] for c in listed.json['capsules']])

    def test_a_second_with_the_token_is_refused_and_names_the_first(
            self, mock_network, mock_create):
        first = self._post()
        again = self._post(name='another')
        self.assertEqual(409, again.status_int, again.text)
        error = again.json['errors'][0]
        self.assertEqual('capsule.duplicate-client-token', error['code'])
        self.assertEqual(first.json['uuid'], error['uuid'])
        # Nothing of the second was kept, its members neither.
        self.assertEqual(
            [first.json['uuid']],
            [c.uuid for c in objects.Capsule.list(self.context)])
        self.assertEqual(1, mock_create.call_count)

    def test_the_token_is_free_again_once_the_capsule_is_gone(
            self, mock_network, mock_create):
        first = self._post()
        objects.Capsule.get_by_uuid(
            self.context, first.json['uuid']).destroy(self.context)
        self.assertEqual(202, self._post().status_int)

    def test_another_project_may_use_the_same_token(
            self, mock_network, mock_create):
        self.assertEqual(202, self._post().status_int)
        other = objects.Capsule(self.context, name='theirs',
                                client_token='pod-uid-1')
        other.project_id = 'another-project'
        other.create(self.context)

    def test_capsules_without_a_token_are_not_held_apart(
            self, mock_network, mock_create):
        self.assertEqual(202, self._post(token=None, name='a').status_int)
        self.assertEqual(202, self._post(token=None, name='b').status_int)

    def test_the_token_is_not_taken_before_its_version(
            self, mock_network, mock_create):
        old = self._post(
            headers={'OpenStack-API-Version': 'container 1.85'})
        self.assertEqual(400, old.status_int, old.text)

    def test_one_made_without_a_token_shows_none(
            self, mock_network, mock_create):
        made = self._post(token=None)
        self.assertIsNone(made.json['client_token'])
