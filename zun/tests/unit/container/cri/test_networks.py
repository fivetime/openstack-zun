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
