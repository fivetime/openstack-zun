#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
#    implied. See the License for the specific language governing
#    permissions and limitations under the License.

"""What a versioned notification carries is on the record to carry.

csp read a week of Zun notifications and found fields that were never
filled: every address's MAC and interface name, a capsule member's host,
and the runtime of every capsule and member. The MAC was read from a key
nothing wrote; the rest had a source nobody consulted.
"""

import json
import os
import subprocess
import sys
from unittest import mock

from os_vif.objects import fixed_ip as osv_fixed_ip
from os_vif.objects import network as osv_network
from os_vif.objects import route as osv_route
from os_vif.objects import subnet as osv_subnet
from os_vif.objects import vif as osv_vif

from zun.common import consts
from zun.common import rpc
from zun.compute import manager
from zun.compute import notifications
from zun.container.cri import driver as cri_driver
from zun.container import driver as driver_module
from zun.network import neutron
from zun import objects
from zun.objects import vif as vif_objects
from zun.tests import base
from zun.tests.unit.db import base as db_base
from zun.tests.unit.db import utils

NET = 'b2d8a3c4-0b5e-4c38-9a5a-4f2b1c8d9e70'
PORT = '2f9a1c7e-6b3d-4e8a-9c1f-0d2e3b4a5c6d'
MAC = 'fa:16:3e:12:34:56'


def _data(call):
    primitive = call[0][2]
    return primitive['zun_object.data']


class TheNeutronAnswerKeepsItsMac(base.TestCase):

    def test_an_address_records_the_ports_mac(self):
        api = neutron.NeutronAPI.__new__(neutron.NeutronAPI)
        api.update_port = mock.Mock(return_value={'port': {
            'id': PORT, 'mac_address': MAC, 'fixed_ips': [
                {'ip_address': '10.0.0.5', 'subnet_id': 's-4'},
                {'ip_address': 'fd00::5', 'subnet_id': 's-6'}]}})

        addresses, _port = api.create_or_update_port(
            mock.Mock(uuid='c-1', host='h-1'), NET,
            {'port': PORT, 'preserve_on_delete': True}, 'compute:zun')

        self.assertEqual([MAC, MAC], [a['mac_addr'] for a in addresses])


class TheMacIsBackfilledAtStart(db_base.DbTestCase):

    def _manager(self):
        fake = mock.Mock(host='host-1')
        fake.driver = mock.Mock(spec=driver_module.ContainerDriver)
        return fake

    def _record(self, mac=None):
        addr = {'addr': '10.0.0.5', 'version': 4, 'port': PORT,
                'subnet_id': 's-4', 'preserve_on_delete': False}
        if mac:
            addr['mac_addr'] = mac
        return utils.create_test_container(
            context=self.context, host='host-1', addresses={NET: [addr]})

    def test_a_record_without_a_mac_gets_the_ports(self):
        record = self._record()
        with mock.patch.object(neutron, 'NeutronAPI') as api:
            api.return_value.list_ports.return_value = {
                'ports': [{'id': PORT, 'mac_address': MAC}]}
            manager.Manager._backfill_mac_addresses(self._manager(),
                                                    self.context)

        api.return_value.list_ports.assert_called_once_with(
            id=[PORT], fields=['id', 'mac_address'])
        saved = objects.Container.get_by_uuid(self.context, record.uuid)
        self.assertEqual(MAC, saved.addresses[NET][0]['mac_addr'])

    def test_a_host_whose_records_have_it_asks_nothing(self):
        self._record(mac=MAC)
        with mock.patch.object(neutron, 'NeutronAPI') as api:
            manager.Manager._backfill_mac_addresses(self._manager(),
                                                    self.context)

        api.assert_not_called()

    def test_neutron_not_answering_leaves_the_record_alone(self):
        record = self._record()
        with mock.patch.object(neutron, 'NeutronAPI') as api:
            api.return_value.list_ports.side_effect = RuntimeError('down')
            manager.Manager._backfill_mac_addresses(self._manager(),
                                                    self.context)

        saved = objects.Container.get_by_uuid(self.context, record.uuid)
        self.assertNotIn('mac_addr', saved.addresses[NET][0])


class TheSandboxRecordsItsRuntime(base.TestCase):

    def setUp(self):
        super(TheSandboxRecordsItsRuntime, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.driver.runtime_stub.RunPodSandbox.return_value = mock.Mock(
            pod_sandbox_id='sb-1')
        for name in ('_write_cni_metadata', '_apply_pod_ceiling',
                     '_apply_host_io_limits'):
            p = mock.patch.object(cri_driver.CriDriver, name)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(cri_driver.CriDriver, '_get_sandbox_config',
                              return_value=cri_driver.api_pb2.
                              PodSandboxConfig())
        p.start()
        self.addCleanup(p.stop)

    def _capsule(self, runtime):
        return mock.Mock(uuid='c-1', runtime=runtime, dns=None,
                         dns_search=None, annotations={})

    def test_a_capsule_naming_none_records_the_nodes_default(self):
        cri_driver.CONF.set_override('container_runtime', 'kata-qemu')
        capsule = self._capsule(None)

        self.driver._create_pod_sandbox(mock.Mock(), capsule, [])

        self.assertEqual('kata-qemu', capsule.runtime)
        request = self.driver.runtime_stub.RunPodSandbox.call_args[0][0]
        self.assertEqual('kata-qemu', request.runtime_handler)

    def test_a_capsule_naming_one_keeps_it(self):
        cri_driver.CONF.set_override('container_runtime', 'kata-qemu')
        capsule = self._capsule('runc')

        self.driver._create_pod_sandbox(mock.Mock(), capsule, [])

        self.assertEqual('runc', capsule.runtime)
        request = self.driver.runtime_stub.RunPodSandbox.call_args[0][0]
        self.assertEqual('', request.runtime_handler)


class VersionedTestCase(db_base.DbTestCase):

    def setUp(self):
        super(VersionedTestCase, self).setUp()
        patcher = mock.patch.object(rpc, 'get_versioned_notifier')
        self.versioned = patcher.start().return_value
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(rpc, 'get_notifier', return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fill(self, obj, uuid, **kwargs):
        record = utils.get_test_container(uuid=uuid, **kwargs)
        for field in ('uuid', 'container_id', 'name', 'project_id',
                      'user_id', 'image', 'cpu', 'memory', 'disk', 'status',
                      'status_reason', 'task_state', 'host', 'labels',
                      'addresses', 'restart_policy', 'runtime', 'exit_code',
                      'created_at', 'started_at', 'updated_at'):
            setattr(obj, field, record.get(field))
        return obj

    def _capsule(self, **kwargs):
        capsule = self._fill(objects.Capsule(self.context),
                             'ea8e2a25-2901-438d-8157-de7ffd68d051',
                             **kwargs)
        member = self._fill(objects.CapsuleContainer(self.context),
                            '6d1c3c1a-6f43-4d8d-9a8b-5a9f3b1c2d3e',
                            host=None, addresses={})
        capsule.containers = [member]
        capsule.init_containers = []
        return capsule, member


class AMemberSaysWhereItRuns(VersionedTestCase):

    def test_with_its_capsule_at_hand(self):
        capsule, _member = self._capsule(host='zun-worker4')

        notifications.notify(self.context, capsule, 'create', 'end')

        child = _data(self.versioned.info.call_args_list[1])
        self.assertEqual('zun-worker4', child['host'])

    def test_looked_up_when_it_is_sent_on_its_own(self):
        capsule, member = self._capsule(host='zun-worker4')
        with mock.patch.object(notifications, '_capsule_of',
                               return_value=capsule):
            notifications.notify_state_change(
                self.context, member, {'status': consts.STOPPED})

        data = _data(self.versioned.info.call_args)
        self.assertEqual('zun-worker4', data['host'])
        self.assertEqual(capsule.uuid, data['capsule_uuid'])


class AnAddressNamesItsInterface(VersionedTestCase):

    def _vif_state(self, port, name):
        vif = osv_vif.VIFOpenVSwitch(id=port, address=MAC, vif_name=name)
        return vif_objects.VIFState(default_vif=vif).obj_to_primitive()

    def test_a_capsule_reports_mac_and_host_side_interface(self):
        capsule, _member = self._capsule(
            host='zun-worker4',
            addresses={NET: [{'addr': '10.0.0.5', 'version': 4,
                              'port': PORT, 'mac_addr': MAC,
                              'subnet_id': 's-4'}]})
        capsule.cni_metadata = {
            consts.CNI_METADATA_VIF: self._vif_state(PORT, 'tap2f9a1c7e-6b')}

        notifications.notify(self.context, capsule, 'create', 'end')

        ip = _data(self.versioned.info.call_args_list[0])[
            'ip_addresses'][0]['zun_object.data']
        self.assertEqual(MAC, ip['mac'])
        self.assertEqual('tap2f9a1c7e-6b', ip['device_name'])
        self.assertEqual({'subnet_id': 's-4'}, ip['meta'])

    def test_a_container_without_a_vif_has_no_interface_name(self):
        capsule, _member = self._capsule(
            addresses={NET: [{'addr': '10.0.0.5', 'version': 4,
                              'port': PORT, 'mac_addr': MAC}]})
        capsule.cni_metadata = None

        notifications.notify(self.context, capsule, 'create', 'end')

        ip = _data(self.versioned.info.call_args_list[0])[
            'ip_addresses'][0]['zun_object.data']
        self.assertEqual(MAC, ip['mac'])
        self.assertIsNone(ip['device_name'])
        # An entry without one says nothing rather than a null.
        self.assertEqual({}, ip['meta'])


#: Run where nothing has imported os-vif's network objects, as in zun-api.
_READ_IN_API = """
import json, sys
from zun import objects  # noqa: F401 -- zun-api has its own objects
from zun.compute import notifications
class Record(object):
    uuid = 'c-1'
    cni_metadata = {'vif': json.loads(sys.stdin.read())}
print(json.dumps(notifications._device_names(Record())))
"""


class TheApiReadsTheInterfaceNameToo(base.TestCase):
    """zun-api sends the update for the delete it accepts.

    On production that one update of a capsule had no interface name while
    every event zun-compute sent had it: the VIF nests os-vif's network
    objects, whose classes zun-api had never imported.
    """

    def test_a_process_with_no_network_driver_reads_it(self):
        network = osv_network.Network(
            id=NET, bridge='br-int', subnets=osv_subnet.SubnetList(objects=[
                osv_subnet.Subnet(
                    cidr='10.0.0.0/24',
                    ips=osv_fixed_ip.FixedIPList(objects=[
                        osv_fixed_ip.FixedIP(address='10.0.0.5')]),
                    routes=osv_route.RouteList(objects=[]))]))
        vif = osv_vif.VIFOpenVSwitch(id=PORT, address=MAC,
                                     vif_name='tap2f9a1c7e-6b',
                                     network=network)
        state = vif_objects.VIFState(default_vif=vif).obj_to_primitive()
        root = os.path.dirname(os.path.dirname(os.path.abspath(
            notifications.__file__)))
        env = dict(os.environ,
                   PYTHONPATH=os.pathsep.join(
                       [os.path.dirname(root)] + [p for p in os.environ.get(
                           'PYTHONPATH', '').split(os.pathsep) if p]))

        out = subprocess.run(
            [sys.executable, '-c', _READ_IN_API],
            input=json.dumps(state, default=str), capture_output=True,
            text=True, env=env, timeout=120, check=True).stdout

        self.assertEqual({PORT: 'tap2f9a1c7e-6b'},
                         json.loads(out.strip().splitlines()[-1]))
