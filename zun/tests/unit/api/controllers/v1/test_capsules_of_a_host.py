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

"""Which capsules a host held, and which of them are to be moved.

One who empties a host that has lost power asks for the capsules on it
that carry a label. The listing of containers answered that; the listing
of capsules took the question and answered with every capsule there is.
"""

from oslo_utils import uuidutils

from zun.common import consts
from zun.tests.unit.api import base as api_base
from zun.tests.unit.db import utils

OLD = {'OpenStack-API-Version': 'container 1.82'}
NEW = {'OpenStack-API-Version': 'container 1.83'}


class TestCapsulesOfAHost(api_base.FunctionalTest):

    def setUp(self):
        super(TestCapsulesOfAHost, self).setUp()
        self.made = {}
        for name, host, labels in (
                ('moved', 'node-1', {'HA_Enabled': 'True', 'app': 'a'}),
                ('left', 'node-1', {'app': 'a'}),
                ('declined', 'node-1', {'HA_Enabled': 'False'}),
                ('elsewhere', 'node-2', {'HA_Enabled': 'True'})):
            self.made[name] = utils.create_test_container(
                context=self.context, uuid=uuidutils.generate_uuid(),
                name=name, host=host, labels=labels, status='Running',
                container_type=consts.TYPE_CAPSULE)['uuid']
        # Not a capsule, whatever it carries.
        utils.create_test_container(
            context=self.context, uuid=uuidutils.generate_uuid(),
            name='plain', host='node-1', labels={'HA_Enabled': 'True'})

    def _names(self, query, headers=NEW):
        response = self.get('/v1/capsules?' + query, headers=headers)
        self.assertEqual(200, response.status_int)
        return sorted(c['name'] for c in response.json['capsules'])

    def test_those_of_a_host(self):
        self.assertEqual(['declined', 'left', 'moved'],
                         self._names('host=node-1'))

    def test_those_that_carry_a_label_and_its_value(self):
        self.assertEqual(['elsewhere', 'moved'],
                         self._names('labels=HA_Enabled=True'))

    def test_a_label_without_a_value_is_asked_for_by_its_key(self):
        self.assertEqual(['declined', 'elsewhere', 'moved'],
                         self._names('labels=HA_Enabled'))

    def test_every_label_asked_for_must_be_carried(self):
        self.assertEqual(['moved'],
                         self._names('labels=HA_Enabled=True,app=a'))

    def test_those_to_move_off_a_host(self):
        self.assertEqual(
            ['moved'], self._names('host=node-1&labels=HA_Enabled=True'))

    def test_a_host_and_a_few_fields_together(self):
        response = self.get('/v1/capsules?host=node-2&fields=host',
                            headers=NEW)
        self.assertEqual(
            [{'uuid': self.made['elsewhere'], 'host': 'node-2'}],
            response.json['capsules'])

    def test_labels_are_not_among_a_few_fields(self):
        response = self.get('/v1/capsules?labels=app&fields=host',
                            headers=NEW, expect_errors=True)
        self.assertEqual(400, response.status_int)

    def test_the_next_page_is_asked_the_same_question(self):
        response = self.get(
            '/v1/capsules?host=node-1&labels=app%3Da&limit=1', headers=NEW)
        self.assertIn('host=node-1', response.json['next'])
        self.assertIn('labels=app', response.json['next'])

    def test_a_caller_of_before_is_answered_as_before(self):
        self.assertEqual(
            ['declined', 'elsewhere', 'left', 'moved'],
            self._names('host=node-1&labels=HA_Enabled=True', headers=OLD))
