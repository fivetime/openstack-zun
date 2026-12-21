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

"""A sandbox is given every network that was asked for."""

from unittest import mock

import os_vif
from os_vif.objects import vif as osv_vif

from zun.common import consts
from zun.common import exception
from zun.container.cri import driver as cri_driver
from zun.tests import base


def _vif(port):
    return osv_vif.VIFOpenVSwitch(
        id=port['id'], address='fa:16:3e:00:00:%02x' % port['n'],
        vif_name='tap%d' % port['n'])


class SandboxNetworksTest(base.TestCase):

    def setUp(self):
        super().setUp()
        os_vif.initialize()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.capsule = mock.Mock(security_groups=[], project_id='p',
                                 addresses=None)
        self.neutron = mock.Mock()
        self.neutron.create_or_update_port.side_effect = self._port
        for target, value in (
                (mock.patch.object(cri_driver.neutron, 'NeutronAPI',
                                   return_value=self.neutron), None),
                (mock.patch.object(cri_driver.utils,
                                   'get_security_group_ids',
                                   return_value=[]), None),
                (mock.patch.object(
                    cri_driver.CriDriver, '_vif_of_port',
                    side_effect=lambda api, port: (
                        _vif(port), port['subnets'])), None)):
            target.start()
            self.addCleanup(target.stop)
        self.made = []

    def _port(self, capsule, network_id, requested, owner, groups,
              set_binding_host=False):
        n = len(self.made) + 1
        if network_id == 'broken':
            raise exception.ZunException('no address left')
        port = {'id': '00000000-0000-0000-0000-00000000000%d' % n, 'n': n,
                'subnets': {'s%d' % n: {'dns_nameservers': ['10.0.%d.2' % n]}}}
        self.made.append(network_id)
        return [{'addr': '10.0.%d.5' % n, 'port': port['id'],
                 'preserve_on_delete': False}], port

    def _write(self, *networks):
        return self.driver._write_cni_metadata(
            mock.Mock(), self.capsule, [{'network': n} for n in networks])

    def _vifs(self):
        state = self.capsule.cni_metadata[consts.CNI_METADATA_VIF]
        data = state['versioned_object.data']
        extra = data.get('additional_vifs') or {}
        return (data['default_vif']['versioned_object.data']['vif_name'],
                {name: v['versioned_object.data']['vif_name']
                 for name, v in extra.items()})

    def test_one_network_is_the_default_interface(self):
        self._write('net-a')

        self.assertEqual(['net-a'], list(self.capsule.addresses))
        self.assertEqual(('tap1', {}), self._vifs())

    def test_each_further_network_is_an_interface_of_its_own(self):
        servers = self._write('net-a', 'net-b', 'net-c')

        self.assertEqual(['net-a', 'net-b', 'net-c'],
                         list(self.capsule.addresses))
        self.assertEqual(('tap1', {'eth1': 'tap2', 'eth2': 'tap3'}),
                         self._vifs())
        # The resolver is the first network's: it has the default route.
        self.assertEqual(['10.0.1.2'], servers)

    def test_a_network_named_twice_is_refused(self):
        self.assertRaises(exception.Invalid, self._write, 'net-a', 'net-a')

    def test_a_port_made_before_one_that_failed_is_on_the_record(self):
        # What releases the ports of a failed create reads the addresses.
        self.assertRaises(exception.ZunException,
                          self._write, 'net-a', 'broken')

        self.assertEqual(['net-a'], list(self.capsule.addresses))


class AttachAndDetachTest(base.TestCase):
    """A network is given or taken while the container is not running.

    A sandbox has its interfaces from when it was made, so the change is
    put on the record and a new sandbox is made as the container starts.
    """

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.neutron = mock.Mock()
        self.neutron.create_or_update_port.return_value = (
            [{'addr': '10.0.2.5', 'port': 'port-b',
              'preserve_on_delete': False}], {'id': 'port-b'})
        for target in (
                mock.patch.object(cri_driver.neutron, 'NeutronAPI',
                                  return_value=self.neutron),
                mock.patch.object(cri_driver.utils,
                                  'get_security_group_ids',
                                  return_value=[])):
            target.start()
            self.addCleanup(target.stop)
        self.container = mock.Mock(
            uuid='u-1', status=consts.STOPPED, runtime='kata-qemu',
            security_groups=[], project_id='p',
            addresses={'net-a': [{'addr': '10.0.1.5', 'port': 'port-a',
                                  'preserve_on_delete': False}]})

    def _attach(self, network='net-b'):
        self.driver.network_attach(mock.Mock(), self.container,
                                   {'network': network})

    def test_a_network_is_put_on_the_record_of_a_stopped_container(self):
        self._attach()

        self.assertEqual(['net-a', 'net-b'], list(self.container.addresses))
        self.assertEqual('port-b',
                         self.container.addresses['net-b'][0]['port'])
        self.container.save.assert_called_once()

    def test_one_that_never_ran_can_be_given_a_network_too(self):
        self.container.status = consts.CREATED
        self._attach()

        self.assertIn('net-b', self.container.addresses)

    def test_a_running_container_is_refused_and_told_what_to_do(self):
        self.container.status = consts.RUNNING

        error = self.assertRaises(exception.Invalid, self._attach)

        self.assertIn('Stop the container, attach the network, and start it '
                      'again', str(error))
        self.neutron.create_or_update_port.assert_not_called()

    def test_a_network_it_is_on_already_is_refused(self):
        self.assertRaises(exception.ZunException, self._attach, 'net-a')

    def test_a_network_is_taken_and_its_port_released(self):
        self._attach()
        self.driver.network_detach(mock.Mock(), self.container, 'net-b')

        self.assertEqual(['net-a'], list(self.container.addresses))
        self.neutron.delete_or_unbind_ports.assert_called_once_with(
            {'port-b'}, {'port-b'})

    def test_a_port_the_creator_brought_is_only_unbound(self):
        self.container.addresses['net-b'] = [
            {'addr': '10.0.2.9', 'port': 'theirs',
             'preserve_on_delete': True}]
        self.driver.network_detach(mock.Mock(), self.container, 'net-b')

        self.neutron.delete_or_unbind_ports.assert_called_once_with(
            {'theirs'}, set())

    def test_the_last_network_cannot_be_taken(self):
        self.assertRaises(exception.Invalid, self.driver.network_detach,
                          mock.Mock(), self.container, 'net-a')

    def test_a_running_container_keeps_its_networks(self):
        self._attach()
        self.container.status = consts.RUNNING

        self.assertRaises(exception.Invalid, self.driver.network_detach,
                          mock.Mock(), self.container, 'net-b')


class BehindItsRecordTest(base.TestCase):
    """Whether the sandbox has the interfaces the record says it should."""

    def setUp(self):
        super().setUp()
        os_vif.initialize()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)

    def _container(self, ports, further=(), storage=False):
        from zun import objects
        state = objects.vif.VIFState(
            default_vif=_vif({'id': _ID % 1, 'n': 1}))
        extra = {'eth%d' % (i + 1): _vif({'id': _ID % n, 'n': n})
                 for i, n in enumerate(further)}
        if storage:
            extra['kata-stor0'] = _vif({'id': _ID % 9, 'n': 9})
        if extra:
            state.additional_vifs = extra
        return mock.Mock(
            cni_metadata={consts.CNI_METADATA_VIF: state.obj_to_primitive()},
            addresses={'net-%d' % n: [{'addr': 'a', 'port': _ID % n,
                                       'preserve_on_delete': False}]
                       for n in ports})

    def test_a_sandbox_made_with_what_is_on_record_is_not(self):
        self.assertFalse(self.driver._sandbox_is_behind(
            self._container([1, 2], further=[2])))

    def test_a_network_given_since_puts_it_behind(self):
        self.assertTrue(self.driver._sandbox_is_behind(
            self._container([1, 2])))

    def test_a_network_taken_since_puts_it_behind(self):
        self.assertTrue(self.driver._sandbox_is_behind(
            self._container([1], further=[2])))

    def test_the_storage_interface_is_no_network_of_the_tenant(self):
        self.assertFalse(self.driver._sandbox_is_behind(
            self._container([1], storage=True)))

    def test_a_container_with_no_record_of_interfaces_is_left_alone(self):
        container = mock.Mock(cni_metadata=None, addresses={'n': []})
        self.assertFalse(self.driver._sandbox_is_behind(container))


_ID = '00000000-0000-0000-0000-00000000000%d'
