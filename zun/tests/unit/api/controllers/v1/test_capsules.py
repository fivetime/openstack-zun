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

import json
from unittest import mock
from unittest.mock import patch

from oslo_utils import uuidutils
from webtest.app import AppError

from zun.api.controllers.v1 import capsules
from zun.common import consts
from zun.common import exception
from zun.common import policies
import zun.conf
from zun.container.cri import hostsfile
from zun.db import api as db_api
from zun import objects
from zun.tests.unit.api import base as api_base
from zun.tests.unit.db import utils

CONF = zun.conf.CONF


class TestCheckCapsuleTemplate(api_base.FunctionalTest):
    def test_check_capsule_template(self):
        with self.assertRaisesRegex(
            exception.InvalidCapsuleTemplate, "kind fields need to "
                                              "be set as capsule or Capsule"):
            params = ({"kind": "test", "metadata": {},
                       "spec": {"containers": []}})
            capsules.check_capsule_template(params)

        with self.assertRaisesRegex(
                exception.InvalidCapsuleTemplate, "No Spec found"):
            params = ({"kind": "capsule", "metadata": {}})
            capsules.check_capsule_template(params)

        with self.assertRaisesRegex(
                exception.InvalidCapsuleTemplate,
                "No valid containers field"):
            params = ({"kind": "capsule", "metadata": {}, "spec": {}})
            capsules.check_capsule_template(params)

        params = ({"kind": "capsule", "metadata": {}, "spec": {
            "containers": [{"image": "test1"}], "restartPolicy": "Always",
        }})
        spec_content, tpl_json = capsules.check_capsule_template(params)
        self.assertEqual(spec_content["restart_policy"], "always")

    def test_check_capsule_template_unicode(self):
        with self.assertRaisesRegex(
                exception.SchemaValidationError,
                "Invalid input for field 'kind'"):
            params = ('{"kind": "test", "metadata": {}, '
                      '"spec": {"containers": []}}')
            capsules.check_capsule_template(params)

        with self.assertRaisesRegex(
                exception.SchemaValidationError,
                "'spec' is a required property"):
            params = ('{"kind": "capsule", "metadata": {}}')
            capsules.check_capsule_template(params)

        with self.assertRaisesRegex(
                exception.SchemaValidationError,
                "Invalid input for field 'spec'"):
            params = ('{"kind": "capsule", "spec": {}, "metadata": {}}')
            capsules.check_capsule_template(params)

        params = ('{"kind": "capsule", "metadata": {}, "spec": {'
                  '"containers": [{"image": "test1"}],'
                  '"restartPolicy": "Always"}}')
        spec_content, tpl_json = capsules.check_capsule_template(params)
        self.assertEqual(spec_content["restart_policy"], "always")


class TestCapsuleController(api_base.FunctionalTest):
    def _post_with_hostname(self, hostname):
        return self.post('/v1/capsules/', params=json.dumps({
            'template': {
                'kind': 'capsule',
                'spec': {'hostname': hostname, 'containers': [{
                    'name': 'c', 'image': 'test',
                    'resources': {'requests': {'cpu': 1, 'memory': 1024}},
                }]},
                'metadata': {'name': 'with-a-hostname'},
            }}), content_type='application/json', expect_errors=True)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_keeps_its_hostname(self, mock_network,
                                               mock_create):
        response = self._post_with_hostname('web-0.sub')
        self.assertEqual(202, response.status_int)
        stored = objects.Capsule.get_by_uuid(self.context,
                                             response.json['uuid'])
        self.assertEqual('web-0.sub', stored.hostname)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_refuses_what_is_not_a_hostname(self, mock_network,
                                                           mock_create):
        for bad in ('-web', 'web-', 'has space', 'x' * 64, 'a/b', ''):
            response = self._post_with_hostname(bad)
            self.assertEqual(400, response.status_int, bad)
        self.assertFalse(mock_create.called)

    def _post_spec(self, version='1.79', **spec):
        return self.post('/v1/capsules/', params=json.dumps({
            'template': {
                'kind': 'capsule', 'metadata': {'name': 'c'},
                'spec': dict(spec, containers=[{'image': 'test'}])}}),
            headers={'OpenStack-API-Version': 'container ' + version},
            content_type='application/json', expect_errors=True)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_a_capsule_s_host_aliases_and_dns_options_are_kept(
            self, mock_network, mock_create):
        response = self._post_spec(
            hostAliases=[
                {'ip': '192.0.2.7', 'hostnames': ['alias.test', 'b.test']},
                {'ip': '2001:db8::7', 'hostnames': ['six.test']}],
            dnsConfig={'options': [{'name': 'ndots', 'value': '5'},
                                   {'name': 'edns0'},
                                   {'name': 'rotate', 'value': None}]})
        self.assertEqual(202, response.status_int)
        stored = objects.Capsule.get_by_uuid(self.context,
                                             response.json['uuid'])
        self.assertEqual(['alias.test:192.0.2.7', 'b.test:192.0.2.7',
                          'six.test:2001:db8::7'], stored.extra_hosts)
        self.assertEqual(['ndots:5', 'edns0', 'rotate'], stored.dns_options)
        # What the node writes of it, whichever way the address is written.
        self.assertEqual(
            [('192.0.2.7', 'alias.test'), ('192.0.2.7', 'b.test'),
             ('2001:db8::7', 'six.test')],
            hostsfile.extra(stored.extra_hosts))

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_a_capsule_may_have_more_aliases_than_a_container(
            self, mock_network, mock_create):
        def aliases(count, name='n%d'):
            return [{'ip': '192.0.2.7',
                     'hostnames': [name % i for i in range(count)]}]

        self.assertEqual(
            202, self._post_spec(hostAliases=aliases(1024)).status_int)
        for over in (aliases(1025), aliases(600, 'n%d.' + 'x' * 200)):
            self.assertEqual(
                400, self._post_spec(hostAliases=over).status_int)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_a_capsule_s_wrong_aliases_and_options_are_refused(
            self, mock_network, mock_create):
        def alias(ip='192.0.2.7', *names):
            return {'hostAliases': [{'ip': ip, 'hostnames': list(names)}]}

        def options(*options):
            return {'dnsConfig': {'options': list(options)}}

        for bad in (alias('192.0.2', 'a'), alias('fe80::1%x\n1.1.1.1 b', 'a'),
                    alias('192.0.2.7'), alias('192.0.2.7', 'a b'),
                    alias('192.0.2.7', 'a\n'), alias('192.0.2.7', '-a'),
                    alias('192.0.2.7', 'x' * 254),
                    {'hostAliases': [{'hostnames': ['a']}]},
                    {'hostAliases': {'ip': '192.0.2.7'}},
                    options({'value': '5'}), options({'name': 'a b'}),
                    options({'name': 'ndots\n'}),
                    options({'name': 'ndots', 'value': '5\n'}),
                    options({'name': 'ndots', 'value': 'x'}),
                    options(*[{'name': 'edns0'}] * 33),
                    # Not taken here, so not to be thought taken.
                    {'dnsConfig': {'nameservers': ['192.0.2.1']}}):
            self.assertEqual(400, self._post_spec(**bad).status_int, bad)
        mock_create.assert_not_called()
        self.assertEqual([], objects.Capsule.list(self.context))

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_aliases_and_dns_options_take_1_79(self, mock_network,
                                               mock_create):
        for field in ({'hostAliases': []}, {'dnsConfig': {}}):
            self.assertEqual(202, self._post_spec(**field).status_int)
            self.assertIn(self._post_spec('1.78', **field).status_int,
                          (400, 406))

    def _post_sized(self, cpu, expect_errors=False):
        params = json.dumps({'template': {
            'kind': 'capsule', 'metadata': {'name': 'capsule-example'},
            'spec': {'containers': [{'image': 'test', 'resources': {
                'requests': {'cpu': cpu, 'memory': 1024}}}]}}})
        return self.post('/v1/capsules/', params=params,
                         content_type='application/json',
                         expect_errors=expect_errors)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_a_capsule_over_its_project_s_quota_is_refused(
            self, mock_neutron_get_network, mock_container_create):
        """And leaves nothing: no record, and no node asked."""
        CONF.set_override('cpu', 3, group='quota')
        self.addCleanup(CONF.clear_override, 'cpu', group='quota')
        self.assertEqual(202, self._post_sized(2).status_int)
        mock_container_create.reset_mock()

        response = self._post_sized(1.5, expect_errors=True)

        self.assertEqual(403, response.status_int)
        self.assertIn("Quota exceeded for resources: ['cpu']",
                      response.json['errors'][0]['detail'])
        mock_container_create.assert_not_called()
        self.assertEqual(
            1, len(objects.Capsule.list(self.context)))
        self.assertEqual(202, self._post_sized(1).status_int)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_the_capsule_too_many_is_refused(
            self, mock_neutron_get_network, mock_container_create):
        CONF.set_override('containers', 1, group='quota')
        self.addCleanup(CONF.clear_override, 'containers', group='quota')
        self.assertEqual(202, self._post_sized(1).status_int)

        response = self._post_sized(1, expect_errors=True)

        self.assertEqual(403, response.status_int)
        self.assertIn("['containers']",
                      response.json['errors'][0]['detail'])

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule(self, mock_neutron_get_network,
                            mock_container_create):
        params = ('{'
                  '"template": '
                  '{"kind": "capsule",'
                  ' "spec": {'
                  '  "containers":'
                  '  [{"env": {"ROOT_PASSWORD": "foo0"}, '
                  '    "name": "test-container", '
                  '    "image": "test",'
                  '    "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}}'
                  '  }]'
                  ' }, '
                  ' "metadata": {"labels": {"foo0": "bar0", "foo1": "bar1"},'
                  '              "name": "capsule-example"}'
                  ' }'
                  '}')
        response = self.post('/v1/capsules/',
                             params=params,
                             content_type='application/json')
        return_value = response.json
        expected_meta_name = "capsule-example"
        expected_meta_labels = {"foo0": "bar0", "foo1": "bar1"}
        expected_memory = '1024'
        expected_cpu = 1.0
        self.assertEqual(return_value["name"], expected_meta_name)
        self.assertEqual(return_value["labels"], expected_meta_labels)
        self.assertEqual(return_value["memory"], expected_memory)
        self.assertEqual(return_value["cpu"], expected_cpu)
        self.assertEqual(202, response.status_int)
        self.assertTrue(mock_container_create.called)
        self.assertTrue(mock_neutron_get_network.called)

    def _pull_policy_stored(self, asked):
        container = {'image': 'test'}
        if asked:
            container['imagePullPolicy'] = asked
        response = self.post('/v1/capsules/', params=json.dumps(
            {'template': {'kind': 'capsule',
                          'metadata': {'name': 'capsule-example'},
                          'spec': {'containers': [container]}}}),
            content_type='application/json')
        self.assertEqual(202, response.status_int)
        capsule = objects.Capsule.get_by_uuid(self.context,
                                              response.json['uuid'])
        return capsule.containers[0].image_pull_policy

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_a_tenant_chooses_the_pull_policy_with_the_image_cache(
            self, mock_network, mock_create):
        self.assertFalse(self.context.is_admin)
        CONF.set_override('controller_url', 'https://controller',
                          group='image_cache')
        for asked in ('never', 'ifnotpresent', 'always'):
            self.assertEqual(asked, self._pull_policy_stored(asked))
        self.assertEqual('always', self._pull_policy_stored(None))

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_the_pull_policy_is_for_admins_without_the_image_cache(
            self, mock_network, mock_create):
        # It would be judged by a store that all the tenants of a node share.
        self.assertEqual('always', self._pull_policy_stored('never'))

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_two_containers(self, mock_neutron_get_network,
                                           mock_container_create):
        params = ('{'
                  '"template": '
                  '{"kind": "capsule",'
                  ' "spec": {'
                  '  "containers":'
                  '  [{"image": "test", "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}}}, '
                  '   {"image": "test1", "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}}}]'
                  ' }, '
                  ' "metadata": {"labels": {"foo0": "bar0"},'
                  '              "name": "capsule-example"}'
                  ' }'
                  '}')
        response = self.post('/v1/capsules/',
                             params=params,
                             content_type='application/json')
        return_value = response.json
        expected_meta_name = "capsule-example"
        expected_meta_labels = {"foo0": "bar0"}
        expected_memory = '2048'
        expected_cpu = 2.0
        self.assertEqual(return_value["name"],
                         expected_meta_name)
        self.assertEqual(return_value["labels"],
                         expected_meta_labels)
        self.assertEqual(return_value["memory"], expected_memory)
        self.assertEqual(return_value["cpu"], expected_cpu)
        self.assertEqual(202, response.status_int)
        self.assertTrue(mock_container_create.called)
        self.assertTrue(mock_neutron_get_network.called)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.api.controllers.v1.capsules.check_capsule_template')
    def test_create_capsule_wrong_kind_set(self, mock_check_template,
                                           mock_container_create):
        params = ('{"template": {"kind": "test",'
                  '"spec": {"containers":'
                  '[{"environment": {"ROOT_PASSWORD": "foo0"}, '
                  '"image": "test1", "resources": '
                  '{"requests": {"cpu": 1, "memory": 1024}}}]}, '
                  '"metadata": {"labels": {"foo0": "bar0"}, '
                  '"name": "capsule-example"}}}')
        mock_check_template.side_effect = exception.InvalidCapsuleTemplate(
            "kind fields need to be set as capsule or Capsule")
        response = self.post_json('/capsules/', params, expect_errors=True)
        self.assertEqual(400, response.status_int)
        self.assertFalse(mock_container_create.called)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.api.controllers.v1.capsules.check_capsule_template')
    def test_create_capsule_less_than_one_container(self, mock_check_template,
                                                    mock_container_create):
        params = ('{"template": {"kind": "capsule",'
                  '"spec": {container:[]}, '
                  '"metadata": {"labels": {"foo0": "bar0"}, '
                  '"name": "capsule-example"}}}')
        mock_check_template.side_effect = exception.InvalidCapsuleTemplate(
            "Capsule need to have one container at least")
        response = self.post_json('/capsules/', params, expect_errors=True)
        self.assertEqual(400, response.status_int)
        self.assertFalse(mock_container_create.called)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.api.controllers.v1.capsules.check_capsule_template')
    def test_create_capsule_no_container_field(self, mock_check_template,
                                               mock_container_create):
        params = ('{"template": {"kind": "capsule",'
                  '"spec": {}, '
                  '"metadata": {"labels": {"foo0": "bar0"}, '
                  '"name": "capsule-example"}}}')
        mock_check_template.side_effect = exception.InvalidCapsuleTemplate(
            "Capsule need to have one container at least")
        self.assertRaises(AppError, self.post, '/capsules/',
                          params=params, content_type='application/json')
        self.assertFalse(mock_container_create.called)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.api.controllers.v1.capsules.check_capsule_template')
    def test_create_capsule_no_container_image(self, mock_check_template,
                                               mock_container_create):
        params = ('{"template": {"kind": "capsule",'
                  '"spec": {container:[{"env": '
                  '{"ROOT_PASSWORD": "foo1"}]}, '
                  '"metadata": {"labels": {"foo0": "bar0"}, '
                  '"name": "capsule-example"}}}')
        mock_check_template.side_effect = exception.InvalidCapsuleTemplate(
            "Container image is needed")
        self.assertRaises(AppError, self.post, '/v1/capsules/',
                          params=params, content_type='application/json')
        self.assertFalse(mock_container_create.called)

    def _post_privileged(self, member):
        spec = {'containers': [{'image': 'test'}]}
        privileged = {'image': 'test-p',
                      'securityContext': {'privileged': True}}
        if member == 'init':
            spec['initContainers'] = [privileged]
        else:
            spec['containers'] = [privileged]
        return self.post_json(
            '/capsules/',
            {'template': {'kind': 'capsule', 'spec': spec,
                          'metadata': {'name': 'capsule-example'}}},
            expect_errors=True)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_privileged_refused_by_policy_leaves_nothing(
            self, mock_neutron_get_network, mock_container_create):
        # capsule:create too: set_rules replaces, and a 403 from a missing
        # rule would pass this for the wrong reason.
        self.policy.set_rules({'capsule:create': '@',
                               'capsule:create:privileged': '!'})
        for member in ('container', 'init'):
            response = self._post_privileged(member)
            self.assertEqual(403, response.status_int, member)
        self.assertFalse(mock_container_create.called)
        self.assertEqual(
            [], objects.Capsule.list(self.context))

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_privileged_allowed_by_policy_reaches_the_record(
            self, mock_neutron_get_network, mock_container_create):
        self.policy.set_rules({'capsule:create': '@',
                               'capsule:create:privileged': '@'})
        for member, field in (('container', 'containers'),
                              ('init', 'init_containers')):
            response = self._post_privileged(member)
            self.assertEqual(202, response.status_int, member)
            capsule = mock_container_create.call_args[0][1]
            self.assertIs(True, getattr(capsule, field)[0].privileged)

    def test_privileged_rule_defaults_to_admin(self):
        rules = {r.name: r.check_str for r in policies.list_rules()}
        self.assertEqual('rule:context_is_admin',
                         rules['capsule:create:privileged'])

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def _runtime_of_a_capsule(self, mock_neutron_get_network,
                              mock_container_create):
        response = self.post_json(
            '/capsules/',
            {'template': {'kind': 'capsule', 'runtime': 'runc',
                          'spec': {'containers': [{'image': 'test'}]},
                          'metadata': {'name': 'capsule-example'}}})
        self.assertEqual(202, response.status_int)
        self.assertEqual(mock_container_create.call_args[0][1].runtime,
                         response.json['runtime'])
        return response.json['runtime']

    def test_the_runtime_a_tenant_names_is_ignored(self):
        self.policy.set_rules({'capsule:create': '@',
                               'capsule:create:runtime': '!'})
        self.assertIsNone(self._runtime_of_a_capsule())

    def test_the_runtime_an_admin_names_is_used(self):
        self.policy.set_rules({'capsule:create': '@',
                               'capsule:create:runtime': '@'})
        self.assertEqual('runc', self._runtime_of_a_capsule())

    def test_runtime_rule_defaults_to_admin(self):
        rules = {r.name: r.check_str for r in policies.list_rules()}
        self.assertEqual('rule:context_is_admin',
                         rules.get('capsule:create:runtime'))

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_init_container_is_validated(
            self, mock_neutron_get_network, mock_container_create):
        # The same fields as a main container: unlisted in the schema, these
        # went straight into the record, and the driver honours privileged.
        for field in ('"privileged": true', '"restartPolicy": "OnFailure"',
                      '"runtime": "runc"'):
            params = ('{"template": {"kind": "capsule", "spec": {'
                      ' "initContainers": [{"image": "test-init", %s}],'
                      ' "containers": [{"image": "test"}]},'
                      ' "metadata": {"name": "capsule-example"}}}' % field)
            response = self.post('/v1/capsules/', params=params,
                                 content_type='application/json',
                                 expect_errors=True)
            self.assertEqual(400, response.status_int, field)
        self.assertFalse(mock_container_create.called)

    def _post_with_init(self, init, containers=None, policy='Always'):
        return self.post(
            '/v1/capsules/',
            params=json.dumps({'template': {
                'kind': 'capsule',
                'metadata': {'name': 'capsule-example'},
                'spec': {'restartPolicy': policy,
                         'initContainers': init,
                         'containers': containers or [{'image': 'test'}]},
            }}),
            content_type='application/json', expect_errors=True)

    @staticmethod
    def _res(cpu, memory):
        return {'requests': {'cpu': cpu, 'memory': memory}}

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_a_sidecar_is_recorded_by_its_restart_policy(
            self, mock_neutron_get_network, mock_container_create):
        response = self._post_with_init(
            [{'image': 'plain'},
             {'image': 'sidecar', 'restartPolicy': 'Always'}])
        self.assertEqual(202, response.status_int)
        capsule = objects.Capsule.list(self.context)[0]
        by_image = {c.image: c.restart_policy
                    for c in capsule.init_containers}
        self.assertEqual({'MaximumRetryCount': '0', 'Name': 'always'},
                         by_image['sidecar'])
        self.assertEqual({'MaximumRetryCount': '10', 'Name': 'on-failure'},
                         by_image['plain'])

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_an_init_container_keeps_its_policy_to_itself(
            self, mock_neutron_get_network, mock_container_create):
        # It reached the main container, whose `always` became on-failure:10.
        self.assertEqual(202, self._post_with_init(
            [{'image': 'plain'}]).status_int)
        capsule = objects.Capsule.list(self.context)[0]
        self.assertEqual({'MaximumRetryCount': '0', 'Name': 'always'},
                         capsule.containers[0].restart_policy)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_probes_are_for_sidecars(
            self, mock_neutron_get_network, mock_container_create):
        probe = {'exec': {'command': ['true']}}
        response = self._post_with_init(
            [{'image': 'plain', 'startupProbe': probe}])
        self.assertEqual(400, response.status_int)
        self.assertFalse(mock_container_create.called)
        response = self._post_with_init(
            [{'image': 'sidecar', 'restartPolicy': 'Always',
              'startupProbe': probe}])
        self.assertEqual(202, response.status_int)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_a_sidecar_counts_as_kubernetes_counts_it(
            self, mock_neutron_get_network, mock_container_create):
        # The pod resources formula: sidecar 1/100 runs beside main 2/200,
        # and beside the init container 4/1024 that starts after it.
        response = self._post_with_init(
            [{'image': 'sidecar', 'restartPolicy': 'Always',
              'resources': self._res(1, 100)},
             {'image': 'plain', 'resources': self._res(4, 1024)}],
            [{'image': 'main', 'resources': self._res(2, 200)}])
        self.assertEqual(202, response.status_int)
        capsule = objects.Capsule.list(self.context)[0]
        self.assertEqual(5, capsule.cpu)
        self.assertEqual('1124', capsule.memory.rstrip('M'))

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_with_init_containers(self,
                                                 mock_neutron_get_network,
                                                 mock_container_create):
        params = ('{'
                  '"template": '
                  '{"kind": "capsule",'
                  ' "spec": {'
                  '  "initContainers":'
                  '  [{"image": "test-init", "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}}}],'
                  '  "containers":'
                  '  [{"image": "test", "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}}}, '
                  '   {"image": "test1", "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}}}]'
                  ' }, '
                  ' "metadata": {"labels": {"foo0": "bar0"},'
                  '              "name": "capsule-example"}'
                  ' }'
                  '}')
        response = self.post('/v1/capsules/',
                             params=params,
                             content_type='application/json')
        return_value = response.json
        expected_meta_name = "capsule-example"
        expected_meta_labels = {"foo0": "bar0"}
        expected_memory = '2048'
        expected_cpu = 2.0

        self.assertEqual(return_value["name"],
                         expected_meta_name)
        self.assertEqual(return_value["labels"],
                         expected_meta_labels)
        self.assertEqual(return_value["memory"], expected_memory)
        self.assertEqual(return_value["cpu"], expected_cpu)
        self.assertEqual(202, response.status_int)
        self.assertTrue(mock_container_create.called)
        self.assertTrue(mock_neutron_get_network.called)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_with_two_init_containers(self,
                                                     mock_neutron_get_network,
                                                     mock_container_create):
        params = ('{'
                  '"template": '
                  '{"kind": "capsule",'
                  ' "spec": {'
                  '  "containers":'
                  '  [{"image": "test", "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}}}],'
                  '  "initContainers":'
                  '  [{"image": "init-test", "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}}}, '
                  '   {"image": "init-test1", "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}}}]'
                  ' }, '
                  ' "metadata": {"labels": {"foo0": "bar0"},'
                  '              "name": "capsule-example"}'
                  ' }'
                  '}')
        response = self.post('/v1/capsules/',
                             params=params,
                             content_type='application/json')
        return_value = response.json
        expected_meta_name = "capsule-example"
        expected_meta_labels = {"foo0": "bar0"}
        expected_memory = '1024'
        expected_cpu = 1.0
        self.assertEqual(return_value["name"],
                         expected_meta_name)
        self.assertEqual(return_value["labels"],
                         expected_meta_labels)
        self.assertEqual(return_value["memory"], expected_memory)
        self.assertEqual(return_value["cpu"], expected_cpu)
        self.assertEqual(202, response.status_int)
        self.assertTrue(mock_container_create.called)
        self.assertTrue(mock_neutron_get_network.called)

    @patch('zun.volume.cinder_api.CinderAPI.ensure_volume_usable')
    @patch('zun.volume.cinder_api.CinderAPI.create_volume')
    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_with_create_new_volume(self,
                                                   mock_neutron_get_network,
                                                   mock_container_create,
                                                   mock_create_volume,
                                                   mock_ensure_volume_usable):
        fake_volume_id = '3259309d-659c-4e20-b354-ee712e64b3b2'
        fake_volume = mock.Mock(id=fake_volume_id)
        mock_create_volume.return_value = fake_volume
        params = ('{'
                  '"template":'
                  '{"kind": "capsule",'
                  ' "spec":'
                  ' {"containers":'
                  '  [{"env": {"ROOT_PASSWORD": "foo0"}, '
                  '    "image": "test", "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}},'
                  '     "volumeMounts": [{"name": "volume1", '
                  '                       "mountPath": "/data1"}]'
                  '   }'
                  '  ],'
                  '  "volumes":'
                  '  [{"name": "volume1",'
                  '    "cinder": {"size": 3, "autoRemove": "True"}'
                  '  }]'
                  ' }, '
                  ' "metadata": {"labels": '
                  '             {"foo0": "bar0", "foo1": "bar1"},'
                  '              "name": "capsule-example"}'
                  ' }'
                  '}')
        response = self.post('/v1/capsules/',
                             params=params,
                             content_type='application/json')
        return_value = response.json
        expected_meta_name = "capsule-example"
        expected_meta_labels = {"foo0": "bar0", "foo1": "bar1"}
        expected_memory = '1024'
        expected_cpu = 1.0
        self.assertEqual(return_value["name"], expected_meta_name)
        self.assertEqual(return_value["labels"], expected_meta_labels)
        self.assertEqual(return_value["memory"], expected_memory)
        self.assertEqual(return_value["cpu"], expected_cpu)
        self.assertEqual(202, response.status_int)
        self.assertTrue(mock_container_create.called)
        self.assertTrue(mock_neutron_get_network.called)
        self.assertTrue(mock_create_volume.called)

    def _post_with_mount(self, mount, volume):
        params = json.dumps({'template': {
            'kind': 'capsule', 'metadata': {'name': 'capsule-example'},
            'spec': {
                'containers': [{
                    'image': 'test',
                    'resources': {'requests': {'cpu': 1, 'memory': 1024,
                                               'disk': 20}},
                    'volumeMounts': [dict(mount, name='v1',
                                          mountPath='/data')]}],
                'volumes': [dict(volume, name='v1')]}}})
        return self.post('/v1/capsules/', params=params,
                         content_type='application/json', expect_errors=True)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_what_a_capsule_can_fill_is_placed_with_it(
            self, mock_neutron_get_network, mock_container_create):
        # More than a project's disk by default, which is not what is
        # looked at here.
        CONF.set_override('disk', -1, group='quota')
        self.addCleanup(CONF.clear_override, 'disk', group='quota')

        # A node's disk holds all of it, whoever asked for how much.
        def disk(volumes, requests):
            params = json.dumps({'template': {
                'kind': 'capsule', 'metadata': {'name': 'capsule-example'},
                'spec': {
                    'containers': [
                        {'image': 'test', 'resources': {'requests': dict(
                            {'cpu': 1, 'memory': 1024}, **r)},
                         'volumeMounts': [
                             {'name': v['name'], 'mountPath': '/' + v['name']}
                             for v in volumes]}
                        for r in requests],
                    'volumes': volumes}}})
            self.assertEqual(202, self.post(
                '/v1/capsules/', params=params,
                content_type='application/json').status_int)
            return mock_container_create.call_args[0][1].disk

        gib = 1024 ** 3
        volumes = [{'name': 'a', 'emptyDir': {}},
                   {'name': 'b', 'emptyDir': {'sizeLimit': 100 * gib}},
                   {'name': 'c', 'emptyDir': {'medium': 'Memory'}}]
        CONF.set_override('default_disk', 10)
        # Where a scratch directory has no size there is none to count.
        self.assertEqual(20, disk(volumes, [{'disk': 20}, {}]))
        CONF.set_override('guest_volume_runtimes', ['kata-qemu'],
                          group='volume')
        # 10 GiB and 100 GiB of files come to 12 and 103 with what their
        # filesystems need.
        self.assertEqual(20 + 10 + 12 + 103, disk(volumes, [{'disk': 20}, {}]))
        self.assertEqual(10, disk([], [{}]))

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_command_and_args_are_entrypoint_and_cmd_as_in_a_pod(
            self, mock_neutron_get_network, mock_container_create):
        # command takes the place of the image's ENTRYPOINT and args of its
        # CMD, each on its own; from 1.74 on, as kubelet has them.
        def member(spec, version='1.74'):
            params = json.dumps({'template': {
                'kind': 'capsule', 'metadata': {'name': 'capsule-example'},
                'spec': {'containers': [dict(
                    {'image': 'test', 'resources': {'requests': {
                        'cpu': 1, 'memory': 1024}}}, **spec)]}}})
            headers = {'OpenStack-API-Version': 'container ' + version}
            self.assertEqual(202, self.post(
                '/v1/capsules/', params=params, headers=headers,
                content_type='application/json').status_int)
            container = mock_container_create.call_args[0][1].containers[0]
            # Empty and unset are the same to the runtime.
            return container.entrypoint or None, container.command or None

        both = {'command': ['/agnhost'], 'args': ['serve', '--port=5000']}
        self.assertEqual((['/agnhost'], ['serve', '--port=5000']),
                         member(both))
        self.assertEqual((['/agnhost'], None),
                         member({'command': ['/agnhost']}))
        self.assertEqual((None, ['serve']), member({'args': ['serve']}))
        self.assertEqual((None, None), member({}))
        # Before 1.74 both were the image's CMD, after its ENTRYPOINT.
        self.assertEqual(
            (None, ['/agnhost', 'serve', '--port=5000']),
            member(both, '1.73'))
        self.assertEqual((None, ['/agnhost']),
                         member({'command': ['/agnhost']}, '1.73'))

    def _post_with_registry(self, registry, version='1.75'):
        params = json.dumps({'template': {
            'kind': 'capsule', 'metadata': {'name': 'capsule-example'},
            'spec': {'containers': [{'image': 'harbor.example.com/app',
                                     'registry': registry}]}}})
        return self.post(
            '/v1/capsules/', params=params, expect_errors=True,
            headers={'OpenStack-API-Version': 'container ' + version},
            content_type='application/json')

    def _registry(self, **kwargs):
        registry = objects.Registry(self.context, **dict(
            {'name': 'mine', 'domain': 'harbor.example.com',
             'username': 'me', 'password': 'secret',
             'project_id': self.context.project_id}, **kwargs))
        registry.create(self.context)
        return registry

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_a_container_names_the_registry_of_its_image(
            self, mock_neutron_get_network, mock_container_create):
        registry = self._registry()
        for ident in (registry.uuid, 'mine'):
            response = self._post_with_registry(ident)
            self.assertEqual(202, response.status_int)
            member = mock_container_create.call_args[0][1].containers[0]
            self.assertEqual(registry.id, member.registry_id)
            self.assertEqual(
                registry.uuid,
                response.json['containers'][0]['registry_id'])
            self.assertNotIn('secret', response.text)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_not_the_registry_of_another_project(
            self, mock_neutron_get_network, mock_container_create):
        registry = self._registry(project_id='another', name='theirs')
        for ident in (registry.uuid, 'theirs', 'none-such'):
            self.assertEqual(
                404, self._post_with_registry(ident).status_int)
        mock_container_create.assert_not_called()
        self.assertEqual([], objects.Capsule.list(self.context))

    def test_a_registry_takes_1_75(self):
        self._registry()
        self.assertEqual(
            400, self._post_with_registry('mine', '1.74').status_int)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_bounds_and_mount_options(
            self, mock_neutron_get_network, mock_container_create):
        response = self._post_with_mount(
            {'readOnly': True, 'subPath': 'logs//app/'}, {'emptyDir': {}})
        self.assertEqual(202, response.status_int)
        capsule = mock_container_create.call_args[0][1]
        volumes = mock_container_create.call_args[1]['requested_volumes']
        volmap = list(volumes.values())[0][0]
        self.assertTrue(volmap.read_only)
        self.assertEqual('logs/app', volmap.sub_path)
        self.assertEqual(20, capsule.disk)
        self.assertEqual(
            [20], [member.disk for member in capsule.containers])

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_refuses_an_empty_dir_above_the_largest(
            self, mock_neutron_get_network, mock_container_create):
        above = {'sizeLimit': 101 * 1024 ** 3}
        # Refused for its own size, not for the project's quota.
        CONF.set_override('disk', -1, group='quota')
        self.addCleanup(CONF.clear_override, 'disk', group='quota')
        response = self._post_with_mount({}, {'emptyDir': above})
        self.assertEqual(202, response.status_int)
        CONF.set_override('guest_volume_runtimes', ['kata'], group='volume')
        self.addCleanup(CONF.clear_override, 'guest_volume_runtimes',
                        group='volume')
        response = self._post_with_mount({}, {'emptyDir': above})
        self.assertEqual(400, response.status_int)
        self.assertIn('100 GiB', response.json['errors'][0]['detail'])
        for allowed in ({'sizeLimit': 100 * 1024 ** 3},
                        dict(above, medium='Memory')):
            response = self._post_with_mount({}, {'emptyDir': allowed})
            self.assertEqual(202, response.status_int)

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_refuses_sub_path_out_of_the_volume(
            self, mock_neutron_get_network, mock_container_create):
        for sub_path in ('/etc', '..', 'a/../../b', '../x'):
            response = self._post_with_mount({'subPath': sub_path},
                                             {'emptyDir': {}})
            self.assertEqual(400, response.status_int, sub_path)
        # Resolved on the node, a link the tenant made would lead anywhere.
        response = self._post_with_mount({'subPath': 'a'}, {
            'nfs': {'export': '10.0.0.1:/share'}})
        self.assertEqual(400, response.status_int)
        self.assertFalse(mock_container_create.called)

    @patch('zun.volume.cinder_api.CinderAPI.ensure_volume_usable')
    @patch('zun.volume.cinder_api.CinderAPI.search_volume')
    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_with_existed_volume(self, mock_neutron_get_network,
                                                mock_container_create,
                                                mock_search_volume,
                                                mock_ensure_volume_usable):
        fake_volume_id = '3259309d-659c-4e20-b354-ee712e64b3b2'
        fake_volume = mock.Mock(id=fake_volume_id)
        mock_search_volume.return_value = fake_volume
        params = ('{'
                  '"template":'
                  '{"kind": "capsule",'
                  ' "spec":'
                  ' {"containers":'
                  '  [{"env": {"ROOT_PASSWORD": "foo0"}, '
                  '    "image": "test", "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}},'
                  '     "volumeMounts": [{"name": "volume1", '
                  '                       "mountPath": "/data1"}]'
                  '   }'
                  '  ],'
                  '  "volumes":'
                  '  [{"name": "volume1",'
                  '    "cinder": {"volumeID": '
                  '    "3259309d-659c-4e20-b354-ee712e64b3b2"}'
                  '  }]'
                  ' }, '
                  ' "metadata": {"labels": '
                  '              {"foo0": "bar0", "foo1": "bar1"},'
                  '              "name": "capsule-example"}'
                  ' }'
                  '}')
        response = self.post('/v1/capsules/',
                             params=params,
                             content_type='application/json')
        return_value = response.json
        expected_meta_name = "capsule-example"
        expected_meta_labels = {"foo0": "bar0", "foo1": "bar1"}
        expected_memory = '1024'
        expected_cpu = 1.0
        self.assertEqual(return_value["name"], expected_meta_name)
        self.assertEqual(return_value["labels"], expected_meta_labels)
        self.assertEqual(return_value["memory"], expected_memory)
        self.assertEqual(return_value["cpu"], expected_cpu)
        self.assertEqual(202, response.status_int)
        self.assertTrue(mock_container_create.called)
        self.assertTrue(mock_neutron_get_network.called)
        self.assertTrue(mock_ensure_volume_usable.called)
        self.assertTrue(mock_search_volume.called)

    @patch('zun.volume.cinder_api.CinderAPI.create_volume')
    @patch('zun.volume.cinder_api.CinderAPI.ensure_volume_usable')
    @patch('zun.volume.cinder_api.CinderAPI.search_volume')
    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_create_capsule_with_two_volumes(self, mock_neutron_get_network,
                                             mock_container_create,
                                             mock_search_volume,
                                             mock_ensure_volume_usable,
                                             mock_create_volume):
        fake_volume_id1 = '3259309d-659c-4e20-b354-ee712e64b3b2'
        fake_volume = mock.Mock(id=fake_volume_id1)
        mock_search_volume.return_value = fake_volume
        fake_volume_id2 = 'ef770cfb-349a-483a-97f6-b86e46e344b8'
        fake_volume = mock.Mock(id=fake_volume_id2)
        mock_create_volume.return_value = fake_volume
        params = ('{'
                  '"template":'
                  '{"kind": "capsule",'
                  ' "spec":'
                  ' {"containers":'
                  '  [{"env": {"ROOT_PASSWORD": "foo0"}, '
                  '    "image": "test", "resources": '
                  '    {"requests": {"cpu": 1, "memory": 1024}},'
                  '     "volumeMounts": [{"name": "volume1", '
                  '                       "mountPath": "/data1"},'
                  '                       {"name": "volume2", '
                  '                       "mountPath": "/data2"}]'
                  '   }'
                  '  ],'
                  '  "volumes":'
                  '  [{"name": "volume1",'
                  '    "cinder": {"volumeID": '
                  '    "3259309d-659c-4e20-b354-ee712e64b3b2"}},'
                  '   {"name": "volume2",'
                  '    "cinder": {"size": 3, "autoRemove": "True"}'
                  '  }]'
                  ' }, '
                  ' "metadata": {"labels": {"foo0": "bar0", "foo1": "bar1"},'
                  '              "name": "capsule-example"}'
                  ' }'
                  '}')
        response = self.post('/v1/capsules/',
                             params=params,
                             content_type='application/json')
        return_value = response.json
        expected_meta_name = "capsule-example"
        expected_meta_labels = {"foo0": "bar0", "foo1": "bar1"}
        expected_memory = '1024'
        expected_cpu = 1.0
        self.assertEqual(return_value["name"], expected_meta_name)
        self.assertEqual(return_value["labels"], expected_meta_labels)
        self.assertEqual(return_value["memory"], expected_memory)
        self.assertEqual(return_value["cpu"], expected_cpu)
        self.assertEqual(202, response.status_int)
        self.assertTrue(mock_container_create.called)
        self.assertTrue(mock_neutron_get_network.called)
        self.assertTrue(mock_ensure_volume_usable.called)
        self.assertTrue(mock_search_volume.called)
        self.assertTrue(mock_create_volume.called)

    @patch('zun.compute.api.API.container_show')
    @patch('zun.objects.Capsule.get_by_uuid')
    @patch('zun.objects.Container.get_by_uuid')
    def test_get_one_by_uuid(self, mock_container_get_by_uuid,
                             mock_capsule_get_by_uuid,
                             mock_container_show):
        test_container = utils.get_test_container()
        test_container_obj = objects.Container(self.context, **test_container)
        mock_container_get_by_uuid.return_value = test_container_obj
        mock_container_show.return_value = test_container_obj

        test_capsule = utils.create_test_container(context=self.context)
        test_capsule_obj = objects.Capsule(self.context, **test_capsule)
        mock_capsule_get_by_uuid.return_value = test_capsule_obj

        response = self.get('/v1/capsules/%s/' % test_capsule['uuid'])

        context = mock_capsule_get_by_uuid.call_args[0][0]
        self.assertIs(False, context.all_projects)
        self.assertEqual(200, response.status_int)
        self.assertEqual(test_capsule['uuid'],
                         response.json['uuid'])

    @patch('zun.compute.api.API.container_show')
    @patch('zun.objects.Capsule.get_by_uuid')
    @patch('zun.objects.Container.get_by_uuid')
    def test_get_one_by_uuid_all_projects(self, mock_container_get_by_uuid,
                                          mock_capsule_get_by_uuid,
                                          mock_container_show):
        test_container = utils.get_test_container()
        test_container_obj = objects.Container(self.context, **test_container)
        mock_container_get_by_uuid.return_value = test_container_obj
        mock_container_show.return_value = test_container_obj

        test_capsule = utils.create_test_container(context=self.context)
        test_capsule_obj = objects.Capsule(self.context, **test_capsule)
        mock_capsule_get_by_uuid.return_value = test_capsule_obj

        response = self.get('/capsules/%s/?all_projects=1' %
                            test_capsule['uuid'])

        context = mock_capsule_get_by_uuid.call_args[0][0]
        self.assertIs(False, context.all_projects)
        self.assertEqual(200, response.status_int)
        self.assertEqual(test_capsule['uuid'],
                         response.json['uuid'])

    @patch('zun.compute.api.API.container_delete')
    @patch('zun.objects.Capsule.get_by_uuid')
    @patch('zun.objects.Capsule.save')
    def test_delete_capsule_by_uuid(self, mock_capsule_save,
                                    mock_capsule_get_by_uuid,
                                    mock_capsule_delete):
        test_capsule = utils.create_test_container(context=self.context)
        test_capsule_obj = objects.Capsule(self.context,
                                           **test_capsule)
        mock_capsule_get_by_uuid.return_value = test_capsule_obj
        mock_capsule_save.return_value = True
        mock_capsule_delete.return_value = True

        capsule_uuid = test_capsule.get('uuid')
        response = self.app.delete('/v1/capsules/%s' % capsule_uuid)

        self.assertTrue(mock_capsule_delete.called)
        self.assertEqual(204, response.status_int)
        # No body at all on a 204: a gateway in front (Envoy) turns one
        # with a body into a 502, though the delete went through.
        self.assertEqual(b'', response.body)
        context = mock_capsule_save.call_args[0][0]
        self.assertIs(False, context.all_projects)

    @patch('zun.compute.api.API.container_delete')
    @patch('zun.objects.Capsule.get_by_uuid')
    @patch('zun.objects.Capsule.save')
    def test_one_on_a_host_that_is_down_is_deleted_later(
            self, mock_save, mock_get, mock_delete):
        capsule = objects.Capsule(self.context, **utils.create_test_container(
            context=self.context, host='h-1'))
        mock_get.return_value = capsule
        mock_delete.side_effect = exception.ContainerHostNotUp(
            container=capsule.uuid, host='h-1')

        response = self.app.delete('/v1/capsules/%s' % capsule.uuid,
                                   expect_errors=True)

        self.assertEqual(409, response.status_int)
        self.assertIn('Try again later', response.text)
        self.assertNotIn('h-1', response.text)
        # The wish to delete it is on the record for its host to find.
        self.assertEqual(consts.CONTAINER_DELETING, capsule.task_state)

    @patch('zun.common.policy.enforce')
    @patch('zun.compute.api.API.container_delete')
    @patch('zun.objects.Capsule.get_by_uuid')
    @patch('zun.objects.Capsule.save')
    def test_delete_capsule_by_uuid_all_projects(self,
                                                 mock_capsule_save,
                                                 mock_capsule_get_by_uuid,
                                                 mock_capsule_delete,
                                                 mock_policy):
        mock_policy.return_value = True
        test_capsule = utils.create_test_container(context=self.context)
        test_capsule_obj = objects.Capsule(self.context,
                                           **test_capsule)
        mock_capsule_get_by_uuid.return_value = test_capsule_obj
        mock_capsule_save.return_value = True
        mock_capsule_delete.return_value = True

        capsule_uuid = test_capsule.get('uuid')
        response = self.app.delete(
            '/v1/capsules/%s/?all_projects=1' % capsule_uuid)

        self.assertTrue(mock_capsule_delete.called)
        self.assertEqual(204, response.status_int)
        context = mock_capsule_save.call_args[0][0]
        self.assertIs(True, context.all_projects)

    def test_delete_capsule_with_uuid_not_found(self):
        uuid = uuidutils.generate_uuid()
        self.assertRaises(AppError, self.app.delete,
                          '/capsules/%s' % uuid)

    @patch('zun.compute.api.API.container_delete')
    @patch('zun.objects.Capsule.get_by_name')
    @patch('zun.objects.Capsule.save')
    def test_delete_capsule_by_name(self, mock_capsule_save,
                                    mock_capsule_get_by_name,
                                    mock_capsule_delete):
        test_capsule = utils.create_test_container(context=self.context)
        test_capsule_obj = objects.Capsule(self.context,
                                           **test_capsule)
        mock_capsule_get_by_name.return_value = test_capsule_obj
        mock_capsule_save.return_value = True
        mock_capsule_delete.return_value = True

        capsule_name = test_capsule.get('name')
        response = self.app.delete('/v1/capsules/%s/' %
                                   capsule_name)

        self.assertTrue(mock_capsule_delete.called)
        self.assertEqual(204, response.status_int)
        context = mock_capsule_save.call_args[0][0]
        self.assertIs(False, context.all_projects)

    @patch('zun.objects.Capsule.destroy')
    @patch('zun.objects.Capsule.get_by_uuid')
    @patch('zun.objects.Capsule.save')
    def test_delete_capsule_a_node_is_still_making(self, mock_capsule_save,
                                                   mock_get_by_uuid,
                                                   mock_destroy):
        from oslo_db import exception as db_exc
        mock_destroy.side_effect = db_exc.DBReferenceError(
            'volume_mapping', 'volume_mapping_ibfk_1', 'container_id',
            'container')
        test_capsule = utils.get_test_container(host=None)
        mock_get_by_uuid.return_value = objects.Capsule(
            self.context, **test_capsule)

        # Forced too: it is the answer to "not yet", for every caller.
        response = self.app.delete(
            '/v1/capsules/%s/?force=True' % test_capsule.get('uuid'),
            expect_errors=True)

        self.assertEqual(409, response.status_int)
        self.assertIn('being created',
                      response.json['errors'][0]['detail'])

    @patch('zun.compute.api.API.container_show')
    @patch('zun.objects.Capsule.list')
    @patch('zun.objects.Container.get_by_uuid')
    def test_get_all_capsules(self, mock_container_get_by_uuid,
                              mock_capsule_list,
                              mock_container_show):
        test_container = utils.get_test_container()
        test_container_obj = objects.Container(self.context,
                                               **test_container)
        mock_container_get_by_uuid.return_value = test_container_obj

        test_capsule = utils.create_test_container(context=self.context)
        test_capsule_obj = objects.Capsule(self.context, **test_capsule)
        mock_capsule_list.return_value = [test_capsule_obj]
        mock_container_show.return_value = test_container_obj

        response = self.app.get('/v1/capsules/')

        mock_capsule_list.assert_called_once_with(mock.ANY,
                                                  1000, None, 'id', 'asc',
                                                  filters=None)
        context = mock_capsule_list.call_args[0][0]
        self.assertIs(False, context.all_projects)
        self.assertEqual(200, response.status_int)
        actual_capsules = response.json['capsules']
        self.assertEqual(1, len(actual_capsules))
        self.assertEqual(test_capsule['uuid'],
                         actual_capsules[0].get('uuid'))

    @patch('zun.compute.api.API.container_show')
    @patch('zun.objects.Capsule.list')
    @patch('zun.objects.Container.get_by_uuid')
    def test_get_all_capsules_all_projects(self,
                                           mock_container_get_by_uuid,
                                           mock_capsule_list,
                                           mock_container_show):
        test_container = utils.get_test_container()
        test_container_obj = objects.Container(self.context,
                                               **test_container)
        mock_container_get_by_uuid.return_value = test_container_obj

        test_capsule = utils.create_test_container(context=self.context)
        test_capsule_obj = objects.Capsule(self.context, **test_capsule)
        mock_capsule_list.return_value = [test_capsule_obj]
        mock_container_show.return_value = test_container_obj

        # To one the rule allows; it is an administrator's by default.
        self.policy.set_rules({'capsule:get_all_all_projects': '@',
                               'capsule:get_all': '@'})
        response = self.app.get('/v1/capsules/?all_projects=1')

        mock_capsule_list.assert_called_once_with(mock.ANY,
                                                  1000, None, 'id', 'asc',
                                                  filters=None)
        context = mock_capsule_list.call_args[0][0]
        self.assertIs(True, context.all_projects)
        self.assertEqual(200, response.status_int)
        actual_capsules = response.json['capsules']
        self.assertEqual(1, len(actual_capsules))
        self.assertEqual(test_capsule['uuid'],
                         actual_capsules[0].get('uuid'))

    @patch('zun.objects.Capsule.list')
    @patch('zun.objects.Container.get_by_uuid')
    def test_get_all_capsules_with_exception(self,
                                             mock_container_get_by_uuid,
                                             mock_capsule_list):
        test_container = utils.get_test_container()
        test_container_obj = objects.Container(self.context,
                                               **test_container)
        mock_container_get_by_uuid.return_value = test_container_obj

        test_capsule = utils.create_test_container(context=self.context)
        test_capsule_obj = objects.Capsule(self.context, **test_capsule)
        mock_capsule_list.return_value = [test_capsule_obj]

        response = self.app.get('/v1/capsules/')

        mock_capsule_list.assert_called_once_with(mock.ANY,
                                                  1000, None, 'id', 'asc',
                                                  filters=None)
        context = mock_capsule_list.call_args[0][0]
        self.assertIs(False, context.all_projects)
        self.assertEqual(200, response.status_int)
        actual_capsules = response.json['capsules']
        self.assertEqual(1, len(actual_capsules))
        self.assertEqual(test_capsule['uuid'],
                         actual_capsules[0].get('uuid'))

    @patch('zun.compute.api.API.container_show')
    @patch('zun.objects.Capsule.list')
    @patch('zun.objects.Capsule.save')
    @patch('zun.objects.Capsule.get_by_uuid')
    def test_get_all_capsules_with_pagination_marker(
            self,
            mock_container_get_by_uuid,
            mock_capsule_save,
            mock_capsule_list,
            mock_capsule_show):
        test_container = utils.get_test_container()
        test_container_obj = objects.Container(self.context,
                                               **test_container)
        mock_container_get_by_uuid.return_value = test_container_obj
        capsule_list = []
        for id_ in range(4):
            test_capsule = utils.create_test_container(
                id=id_, uuid=uuidutils.generate_uuid(),
                name='capsule' + str(id_), context=self.context)
            capsule_list.append(objects.Capsule(self.context,
                                                **test_capsule))
        mock_capsule_list.return_value = capsule_list[-1:]
        mock_capsule_show.return_value = capsule_list[-1]
        mock_capsule_save.return_value = True

        response = self.app.get('/v1/capsules/?limit=3&marker=%s'
                                % capsule_list[2].uuid)

        self.assertEqual(200, response.status_int)
        actual_capsules = response.json['capsules']

        self.assertEqual(1, len(actual_capsules))
        self.assertEqual(actual_capsules[-1].get('uuid'),
                         actual_capsules[0].get('uuid'))


class TestFindContainer(api_base.FunctionalTest):
    """A capsule's members are found across both lists, on real objects.

    The two list fields hold different object types, so adding them directly
    raises, for any capsule with an init container and whichever member asked
    for: mocks of them add up happily.
    """

    def _capsule(self):
        capsule = objects.Capsule(self.context, **utils.get_test_container())
        self.main = objects.CapsuleContainer(
            self.context, **utils.get_test_container(
                uuid=uuidutils.generate_uuid(), name='main'))
        self.init = objects.CapsuleInitContainer(
            self.context, **utils.get_test_container(
                uuid=uuidutils.generate_uuid(), name='init'))
        capsule.containers = [self.main]
        capsule.init_containers = [self.init]
        return capsule

    def test_a_main_container_of_a_capsule_with_an_init_container(self):
        found = capsules.CapsuleController._find_container(
            self._capsule(), 'main')
        self.assertEqual(self.main.uuid, found.uuid)

    def test_an_init_container_by_uuid(self):
        capsule = self._capsule()
        found = capsules.CapsuleController._find_container(
            capsule, self.init.uuid)
        self.assertIsInstance(found, objects.CapsuleInitContainer)

    def test_two_members_have_to_be_told_apart(self):
        self.assertRaises(exception.Invalid,
                          capsules.CapsuleController._find_container,
                          self._capsule(), None)

    def test_exec_goes_by_the_member_not_the_capsule(self):
        # An init container runs while its capsule is Creating, and a pod
        # lets you into it: that is how a stuck one gets looked at.
        response, call = self._exec_into_init()
        self.assertNotEqual(409, response.status_int)
        call.assert_called_once()

    def _exec_into_init(self):
        capsule = self._capsule()
        capsule.status = consts.CREATING
        capsule.host = 'node-1'
        self.init.status = consts.RUNNING
        capsule.init_containers = [self.init]
        with patch('zun.api.utils.get_resource', return_value=capsule), \
                patch('zun.api.controllers.v1.capsules.'
                      'check_policy_on_capsule'), \
                patch('zun.compute.api.API.container_exec',
                      return_value={'output': 'ok'}) as call:
            response = self.post(
                '/v1/capsules/%s/execute?container=%s&command=true&run=true'
                % (capsule.uuid, self.init.uuid), expect_errors=True)
        return response, call

    def test_exec_into_a_member_that_has_stopped_is_refused(self):
        capsule = self._capsule()
        capsule.status = consts.RUNNING
        capsule.host = 'node-1'
        self.main.status = consts.STOPPED
        capsule.containers = [self.main]
        with patch('zun.api.utils.get_resource', return_value=capsule), \
                patch('zun.api.controllers.v1.capsules.'
                      'check_policy_on_capsule'), \
                patch('zun.compute.api.API.container_exec') as call:
            response = self.post(
                '/v1/capsules/%s/execute?container=%s&command=true&run=true'
                % (capsule.uuid, self.main.uuid), expect_errors=True)
        self.assertEqual(409, response.status_int)
        call.assert_not_called()


class TestRefusedCapsuleLeavesNothing(api_base.FunctionalTest):
    """A create that is answered with an error leaves no record.

    The record is made first, for its id; what is checked after it used to
    leave it in Creating for good, with no host to take it away.
    """

    PARAMS = json.dumps({'template': {
        'kind': 'capsule',
        'metadata': {'name': 'refused'},
        'spec': {
            'initContainers': [{'image': 'init', 'resources': {
                'requests': {'cpu': 1, 'memory': 64}}}],
            'containers': [{'image': 'main', 'resources': {
                'requests': {'cpu': 1, 'memory': 64}}}]}}})

    def _left(self):
        found = list(objects.Capsule.list(self.context))
        for kind in (consts.TYPE_CAPSULE_CONTAINER,
                     consts.TYPE_CAPSULE_INIT_CONTAINER):
            found += self.dbapi.list_containers(self.context, kind)
        return found

    def setUp(self):
        super(TestRefusedCapsuleLeavesNothing, self).setUp()
        self.dbapi = db_api._get_dbdriver_instance()

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_a_network_that_is_not_there(self, network, create):
        network.side_effect = exception.NetworkNotFound(network='gone')
        response = self.post('/v1/capsules/', params=self.PARAMS,
                             content_type='application/json',
                             expect_errors=True)
        self.assertEqual(404, response.status_int)
        create.assert_not_called()
        self.assertEqual([], self._left())

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_what_fails_after_its_containers_were_recorded(self, network,
                                                           create):
        with patch.object(capsules.CapsuleController,
                          '_build_requested_volumes',
                          side_effect=exception.Invalid('no')):
            response = self.post('/v1/capsules/', params=self.PARAMS,
                                 content_type='application/json',
                                 expect_errors=True)
        self.assertEqual(400, response.status_int)
        create.assert_not_called()
        self.assertEqual([], self._left())

    @patch('zun.compute.api.API.container_create')
    @patch('zun.network.neutron.NeutronAPI.get_available_network')
    def test_one_that_was_taken_stays(self, network, create):
        response = self.post('/v1/capsules/', params=self.PARAMS,
                             content_type='application/json')
        self.assertEqual(202, response.status_int)
        self.assertEqual(3, len(self._left()))


class TestListingEveryProjectsCapsules(api_base.FunctionalTest):
    """Asking for every project's capsules is asked permission for.

    It was not: `all_projects` was taken from whoever passed it, with
    only the rule for listing one's own (2026-12-29). The database then
    went by the caller's role, so a tenant got its own and no refusal;
    a collector that lists them all to decide what has been deleted has
    to be refused where it may not, not handed a part.
    """

    def test_is_refused_where_the_rule_does_not_allow_it(self):
        rule = 'capsule:get_all_all_projects'
        self.policy.set_rules({
            rule: 'project_id:non_fake',
            'capsule:get_all': 'project_id:fake_project'})

        response = self.get('/v1/capsules/?all_projects=1',
                            expect_errors=True)

        self.assertEqual(403, response.status_int)
        self.assertEqual(
            "Policy doesn't allow %s to be performed." % rule,
            response.json['errors'][0]['detail'])

    @patch('zun.objects.Capsule.list', return_value=[])
    def test_ones_own_are_listed_without_it(self, listed):
        self.policy.set_rules({
            'capsule:get_all_all_projects': 'project_id:non_fake',
            'capsule:get_all': 'project_id:fake_project'})

        self.assertEqual(200, self.get('/v1/capsules/').status_int)
