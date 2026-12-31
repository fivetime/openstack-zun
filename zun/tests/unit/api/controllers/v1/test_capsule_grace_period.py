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

V = {'OpenStack-API-Version': 'container 1.89'}
BEFORE = {'OpenStack-API-Version': 'container 1.88'}


@patch('zun.compute.api.API.container_delete')
@patch('zun.compute.api.API.container_create')
@patch('zun.network.neutron.NeutronAPI.get_available_network')
class TestACapsuleSaysHowLongItTakesToStop(api_base.FunctionalTest):
    """terminationGracePeriodSeconds of a pod, and --grace-period of a delete."""

    def _post(self, grace='unset', headers=V, expect_errors=False):
        spec = {'containers': [{'image': 'test', 'name': 'web'}]}
        if grace != 'unset':
            spec['terminationGracePeriodSeconds'] = grace
        body = {'template': {'kind': 'capsule', 'metadata': {'name': 'c'},
                             'spec': spec}}
        return self.post('/v1/capsules/', params=json.dumps(body),
                         headers=headers, content_type='application/json',
                         expect_errors=expect_errors)

    def _placed(self, made):
        capsule = objects.Capsule.get_by_uuid(self.context,
                                              made.json['uuid'])
        capsule.host = 'node-1'
        capsule.save(self.context)
        return capsule

    def test_what_the_template_asks_for_is_kept(
            self, mock_network, mock_create, mock_delete):
        made = self._post(grace=45)

        self.assertEqual(45, self._placed(made).grace_period)

    def test_one_that_asks_for_none_has_none(
            self, mock_network, mock_create, mock_delete):
        self.assertIsNone(self._placed(self._post()).grace_period)
        self.assertEqual(0, self._placed(self._post(grace=0)).grace_period)

    def test_less_than_no_time_is_refused(
            self, mock_network, mock_create, mock_delete):
        made = self._post(grace=-1, expect_errors=True)

        self.assertEqual(400, made.status_int)

    def test_it_is_not_taken_before_its_version(
            self, mock_network, mock_create, mock_delete):
        made = self._post(grace=45, headers=BEFORE, expect_errors=True)

        self.assertEqual(400, made.status_int)

    def test_a_delete_without_a_time_gives_none(
            self, mock_network, mock_create, mock_delete):
        capsule = self._placed(self._post(grace=45))

        self.delete('/v1/capsules/' + capsule.uuid, headers=V)

        self.assertEqual(1, mock_delete.call_count)
        self.assertEqual((), mock_delete.call_args.args[2:])
        self.assertEqual({}, mock_delete.call_args.kwargs)

    def test_a_delete_with_a_time_passes_it_on(
            self, mock_network, mock_create, mock_delete):
        capsule = self._placed(self._post(grace=45))

        self.delete('/v1/capsules/%s?grace_period=5' % capsule.uuid,
                    headers=V)

        self.assertEqual({'grace_period': 5}, mock_delete.call_args.kwargs)

    def test_a_delete_with_no_time_at_all_passes_that_on(
            self, mock_network, mock_create, mock_delete):
        capsule = self._placed(self._post(grace=45))

        self.delete('/v1/capsules/%s?grace_period=0' % capsule.uuid,
                    headers=V)

        self.assertEqual({'grace_period': 0}, mock_delete.call_args.kwargs)

    def test_a_time_that_is_none_is_refused(
            self, mock_network, mock_create, mock_delete):
        capsule = self._placed(self._post())

        for bad in ('-1', 'soon', '1.5'):
            answer = self.delete(
                '/v1/capsules/%s?grace_period=%s' % (capsule.uuid, bad),
                headers=V, expect_errors=True)
            self.assertEqual(400, answer.status_int, bad)
        mock_delete.assert_not_called()

    def test_the_time_of_a_delete_is_not_taken_before_its_version(
            self, mock_network, mock_create, mock_delete):
        capsule = self._placed(self._post())

        answer = self.delete(
            '/v1/capsules/%s?grace_period=5' % capsule.uuid,
            headers=BEFORE, expect_errors=True)

        self.assertEqual(400, answer.status_int)
        mock_delete.assert_not_called()
