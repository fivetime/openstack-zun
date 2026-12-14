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

from unittest import mock

import cotyledon
import fixtures
from oslo_concurrency import lockutils

from zun.cni.daemon import service
from zun.tests import base


class TestCNIDaemonServiceManager(base.TestCase):

    @mock.patch.object(cotyledon.ServiceManager, 'register_hooks')
    @mock.patch.object(cotyledon.ServiceManager, 'add')
    @mock.patch.object(cotyledon.ServiceManager, '__init__',
                       return_value=None)
    def test_workers_are_forked(self, sm_init, add, hooks):
        # Python 3.14 defaults to forkserver; a worker in a fresh
        # interpreter has no parsed configuration and dies on its first
        # option. The registry's manager comes from the same context.
        with mock.patch('multiprocessing.context.ForkContext.Manager') as mgr:
            service.CNIDaemonServiceManager()

        ctx = sm_init.call_args.kwargs['mp_context']
        self.assertEqual('fork', ctx.get_start_method())
        mgr.assert_called_once_with()
        registry = mgr.return_value.dict.return_value
        add.assert_has_calls([
            mock.call(service.CNIDaemonWatcherService, workers=1,
                      args=(registry,)),
            mock.call(service.CNIDaemonServerService, workers=1,
                      args=(registry,))])


class TestPollVifStatus(base.TestCase):
    """A port goes active in the container it is in, and no other."""

    def setUp(self):
        super(TestPollVifStatus, self).setUp()
        self.watcher = service.CNIDaemonWatcherService.__new__(
            service.CNIDaemonWatcherService)
        self.watcher.host = 'node-1'
        self.watcher.neutron_api = mock.Mock()
        # One capsule with shares, one without.
        self.watcher.registry = {
            'with-shares': {'vifs': {
                'eth0': {'id': 'p-eth0-a', 'active': True},
                'kata-stor0': {'id': 'p-stor-a', 'active': False}}},
            'plain': {'vifs': {
                'eth0': {'id': 'p-eth0-b', 'active': False}}},
        }
        self.ports = []
        self.watcher.neutron_api.list_ports.side_effect = (
            lambda **kw: {'ports': self.ports})
        self.useFixture(fixtures.MockPatchObject(lockutils, 'lock'))

    def _active(self, *ids):
        self.ports = [{'id': i, 'status': 'ACTIVE'} for i in ids]

    def test_the_storage_port_of_one_capsule_only(self):
        self._active('p-stor-a')
        self.watcher.poll_vif_status()
        registry = self.watcher.registry
        self.assertTrue(
            registry['with-shares']['vifs']['kata-stor0']['active'])
        # Not taken for the other capsule's, which has no such interface.
        self.assertFalse(registry['plain']['vifs']['eth0']['active'])
        self.assertNotIn('kata-stor0', registry['plain']['vifs'])

    def test_each_capsule_its_own(self):
        self._active('p-stor-a', 'p-eth0-b')
        self.watcher.poll_vif_status()
        registry = self.watcher.registry
        self.assertTrue(
            registry['with-shares']['vifs']['kata-stor0']['active'])
        self.assertTrue(registry['plain']['vifs']['eth0']['active'])


class TestHoldStorageLinks(base.TestCase):

    def setUp(self):
        super(TestHoldStorageLinks, self).setUp()
        self.watcher = service.CNIDaemonWatcherService.__new__(
            service.CNIDaemonWatcherService)

    @mock.patch.object(service.storage_link, 'hold')
    def test_the_links_are_held_on_their_own(self, hold):
        self.config(storage_link_cidr='169.254.64.0/20',
                    storage_server_address='192.0.2.1', group='volume')
        self.watcher.hold_storage_links()
        hold.assert_called_once_with('169.254.64.0/20', '192.0.2.1', 2049)
        # From the start, not a minute after it.
        self.assertTrue(
            self.watcher.hold_storage_links._periodic_run_immediately)

    @mock.patch.object(service.storage_link, 'hold')
    def test_a_node_without_links_is_left_as_it_is(self, hold):
        self.watcher.hold_storage_links()
        self.assertFalse(hold.called)

    @mock.patch.object(service.storage_link, 'hold',
                       side_effect=RuntimeError('nft'))
    def test_a_failure_is_told_and_tried_again(self, hold):
        self.config(storage_link_cidr='169.254.64.0/20',
                    storage_server_address='192.0.2.1', group='volume')
        with mock.patch.object(service.LOG, 'exception') as told:
            self.watcher.hold_storage_links()
        self.assertTrue(told.called)
