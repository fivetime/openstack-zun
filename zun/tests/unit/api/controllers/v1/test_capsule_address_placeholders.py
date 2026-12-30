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

IP = 'a' * 32
IPS = 'b' * 32


@patch('zun.compute.api.API.container_create')
@patch('zun.network.neutron.NeutronAPI.get_available_network')
class TestACapsuleSaysWhichMarksAreItsAddresses(api_base.FunctionalTest):

    def _post(self, marks, version='1.87'):
        spec = {'containers': [{
            'image': 'test', 'env': {'POD_IP': IP},
            'args': ['--advertise=' + IP]}]}
        if marks is not None:
            spec['address_placeholders'] = marks
        return self.post('/v1/capsules/', params=json.dumps({
            'template': {'kind': 'capsule', 'metadata': {'name': 'c'},
                         'spec': spec}}),
            headers={'OpenStack-API-Version': 'container ' + version},
            content_type='application/json', expect_errors=True)

    def test_the_marks_are_kept_with_the_capsule_and_its_members_as_given(
            self, mock_network, mock_create):
        made = self._post({IP: 'podIP', IPS: 'podIPs'})
        self.assertEqual(202, made.status_int, made.text)
        capsule = objects.Capsule.get_by_uuid(self.context,
                                              made.json['uuid'])
        self.assertEqual({IP: 'podIP', IPS: 'podIPs'},
                         capsule.address_placeholders)
        member = capsule.containers[0]
        self.assertEqual({'POD_IP': IP}, member.environment)
        self.assertEqual(['--advertise=' + IP], member.command)
        # What only the maker and the node have a use for is not shown.
        self.assertNotIn('address_placeholders', made.json)

    def test_a_mark_is_32_lowercase_hex_digits(self, mock_network,
                                               mock_create):
        for mark in ('short', 'A' * 32, 'g' * 32, 'a' * 33):
            self.assertEqual(400, self._post({mark: 'podIP'}).status_int,
                             mark)

    def test_a_mark_stands_for_the_first_address_or_all(self, mock_network,
                                                        mock_create):
        self.assertEqual(400, self._post({IP: 'hostIP'}).status_int)

    def test_the_marks_are_not_taken_before_their_version(
            self, mock_network, mock_create):
        self.assertEqual(400,
                         self._post({IP: 'podIP'}, '1.86').status_int)

    def test_one_made_without_marks_has_none(self, mock_network,
                                             mock_create):
        made = self._post(None)
        self.assertFalse(objects.Capsule.get_by_uuid(
            self.context, made.json['uuid']).address_placeholders)
