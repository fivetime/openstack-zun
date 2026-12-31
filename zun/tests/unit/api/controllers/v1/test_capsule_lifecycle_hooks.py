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

import zun.conf
from zun import objects
from zun.tests.unit.api import base as api_base

V = {'OpenStack-API-Version': 'container 1.89'}
BEFORE = {'OpenStack-API-Version': 'container 1.88'}
EXEC = {'exec': {'command': ['drain', '--now']}}


@patch('zun.compute.api.API.container_create')
@patch('zun.network.neutron.NeutronAPI.get_available_network')
class TestAContainerSaysWhatIsDoneBeforeItIsStopped(
        api_base.FunctionalTest):
    """lifecycle.preStop of a pod's container, kept with the container."""

    def _post(self, lifecycle, init=None, grace=None, headers=V):
        web = {'image': 'test', 'name': 'web'}
        if lifecycle is not None:
            web['lifecycle'] = lifecycle
        spec = {'containers': [web]}
        if init:
            spec['initContainers'] = init
        if grace is not None:
            spec['terminationGracePeriodSeconds'] = grace
        body = {'template': {'kind': 'capsule', 'metadata': {'name': 'c'},
                             'spec': spec}}
        return self.post('/v1/capsules/', params=json.dumps(body),
                         headers=headers, content_type='application/json',
                         expect_errors=True)

    def _capsule(self, made):
        self.assertEqual(202, made.status_int, made.text)
        return objects.Capsule.get_by_uuid(self.context, made.json['uuid'])

    def test_a_command_is_kept_as_given(self, mock_network, mock_create):
        capsule = self._capsule(self._post({'preStop': EXEC}))

        self.assertEqual({'preStop': EXEC},
                         capsule.containers[0].healthcheck['k8s_hooks'])

    def test_a_wait_is_kept_as_given(self, mock_network, mock_create):
        hook = {'sleep': {'seconds': 15}}
        capsule = self._capsule(self._post({'preStop': hook}))

        self.assertEqual({'preStop': hook},
                         capsule.containers[0].healthcheck['k8s_hooks'])

    def test_both_are_kept(self, mock_network, mock_create):
        hooks = {'postStart': {'exec': {'command': ['register']}},
                 'preStop': EXEC}
        capsule = self._capsule(self._post(hooks))

        self.assertEqual(hooks,
                         capsule.containers[0].healthcheck['k8s_hooks'])

    def test_a_sidecar_may_have_one(self, mock_network, mock_create):
        capsule = self._capsule(self._post(None, init=[
            {'image': 'test', 'name': 'mesh', 'restartPolicy': 'Always',
             'lifecycle': {'preStop': EXEC}}]))

        self.assertEqual(
            {'preStop': EXEC},
            capsule.init_containers[0].healthcheck['k8s_hooks'])

    def test_one_without_any_keeps_none(self, mock_network, mock_create):
        capsule = self._capsule(self._post(None))

        self.assertNotIn('k8s_hooks',
                         capsule.containers[0].healthcheck or {})

    def test_what_cannot_be_done_is_refused_and_not_dropped(
            self, mock_network, mock_create):
        for bad in ({'preStop': {}},
                    {'preStop': {'exec': {'command': []}}},
                    {'preStop': dict(EXEC, sleep={'seconds': 1})},
                    {'preStop': {'sleep': {'seconds': -1}}},
                    {'preStop': {'httpGet': {'path': '/', 'port': 80}}},
                    {'preStop': {'tcpSocket': {'port': 80}}},
                    {'postStart': {'httpGet': {'path': '/', 'port': 80}}},
                    {'before': EXEC}):
            answer = self._post(bad)
            self.assertEqual(400, answer.status_int, bad)

    def test_a_plain_init_container_has_none(
            self, mock_network, mock_create):
        answer = self._post(None, init=[
            {'image': 'test', 'name': 'migrate',
             'lifecycle': {'preStop': EXEC}}])

        self.assertEqual(400, answer.status_int)

    def test_it_is_not_taken_before_its_version(
            self, mock_network, mock_create):
        self.assertEqual(
            400, self._post({'preStop': EXEC}, headers=BEFORE).status_int)

    def test_a_capsule_shows_the_time_it_will_be_given(
            self, mock_network, mock_create):
        """What this node allows, where the template asked for more."""
        zun.conf.CONF.set_override('capsule_grace_period_max', 60,
                                   group='compute')

        self.assertEqual(45, self._post(None, grace=45).json['grace_period'])
        self.assertEqual(60,
                         self._post(None, grace=7200).json['grace_period'])
        made = self._post(None)
        self.assertIsNone(made.json['grace_period'])
        listed = self.get('/v1/capsules/', headers=V)
        self.assertEqual({45, 60, None}, {
            c['grace_period'] for c in listed.json['capsules']})
