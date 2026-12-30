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

"""A volume is taken from a host that lost power without that host.

Its attachment is ended in Cinder by another, which must say which host
to shut out: so the host's connector is kept when it attaches.
"""

from unittest import mock

from cinderclient import exceptions as cinder_exception
from oslo_serialization import jsonutils

from zun.scheduler import filter_scheduler
from zun.tests import base
from zun.volume import cinder_workflow

CONNECTOR = {'host': 'node-1', 'nqn': 'nqn.2014-08.org.nvmexpress:uuid:1'}


class TestReleasedFromAHostThatIsOff(base.TestCase):

    def setUp(self):
        super().setUp()
        patch = mock.patch('zun.volume.cinder_api.CinderAPI')
        self.api = patch.start().return_value
        self.addCleanup(patch.stop)
        self.workflow = cinder_workflow.CinderWorkflow(self.context)
        self.volmap = mock.Mock(
            cinder_volume_id='vol', container_uuid='member',
            connection_info=jsonutils.dumps(
                {'data': {}, 'connector': CONNECTOR}))

    def _attached_to(self, *servers):
        self.api.get.return_value = mock.Mock(
            attachments=[{'server_id': s, 'attachment_id': 'a-' + s}
                         for s in servers])

    def test_the_host_is_shut_out_and_the_attachment_ended(self):
        self._attached_to('member', 'another')
        order = mock.Mock()
        for name in ('begin_detaching', 'terminate_connection', 'detach'):
            order.attach_mock(getattr(self.api, name), name)

        self.assertTrue(
            self.workflow.release_from_a_host_that_is_off(self.volmap))

        self.assertEqual(
            [mock.call.begin_detaching('vol'),
             mock.call.terminate_connection('vol', CONNECTOR),
             mock.call.detach(self.volmap)], order.mock_calls)

    def test_ended_already_is_what_was_asked_for(self):
        self._attached_to('another')

        self.assertFalse(
            self.workflow.release_from_a_host_that_is_off(self.volmap))

        self.api.begin_detaching.assert_not_called()
        self.api.detach.assert_not_called()

    def test_marked_by_an_earlier_try_it_is_gone_on_with(self):
        self._attached_to('member')
        self.api.begin_detaching.side_effect = cinder_exception.BadRequest(
            400, 'status must be in-use')

        self.assertTrue(
            self.workflow.release_from_a_host_that_is_off(self.volmap))

        self.api.detach.assert_called_once_with(self.volmap)

    def test_attached_before_connectors_were_kept_it_is_still_ended(self):
        self._attached_to('member')
        self.volmap.connection_info = jsonutils.dumps({'data': {}})

        self.assertTrue(
            self.workflow.release_from_a_host_that_is_off(self.volmap))

        self.api.terminate_connection.assert_not_called()
        self.api.detach.assert_called_once_with(self.volmap)

    @mock.patch('zun.volume.cinder_workflow.get_volume_connector')
    @mock.patch('zun.volume.cinder_workflow.get_volume_connector_properties',
                return_value=CONNECTOR)
    def test_the_connector_is_kept_at_the_attach(self, _properties,
                                                 connector):
        connector.return_value.connect_volume.return_value = {'path': '/dev/x'}
        self.api.initialize_connection.return_value = {
            'driver_volume_type': 'rbd', 'data': {}}
        volmap = mock.Mock(cinder_volume_id='vol', container_uuid='member')

        self.workflow.attach_volume(volmap)

        self.assertEqual(
            CONNECTOR, jsonutils.loads(volmap.connection_info)['connector'])


class TestHostsNeverToBeChosen(base.TestCase):

    def test_the_host_a_container_is_moved_off_is_left_out(self):
        scheduler = mock.Mock()
        scheduler.filter_handler.get_filtered_objects.side_effect = \
            lambda filters, hosts, container, spec: list(hosts)
        hosts = [mock.Mock(hostname=name) for name in ('a', 'b', 'c')]

        left = filter_scheduler.FilterScheduler._get_filtered_hosts(
            scheduler, hosts, mock.Mock(), {'ignore_hosts': ['b']})

        self.assertEqual(['a', 'c'], [host.hostname for host in left])
