# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""Shares that the VM of a capsule mounts over a network of the platform's."""

import datetime
import fcntl
import ipaddress
import itertools
import json
import os
import shutil
import tempfile
import time
from unittest import mock

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID
from cryptography.x509.oid import NameOID
from neutronclient.common import exceptions as n_exceptions
from oslo_utils import timeutils

from zun.cni.binding import storage_link as link_binding
from zun.common import consts
from zun.common import exception
from zun.compute import reasons
import zun.conf
from zun.container.cri import driver as cri_driver
from zun import objects
from zun.tests import base
from zun.volume import driver as volume_driver
from zun.volume import manila
from zun.volume import passthrough
from zun.volume import storage_network
from zun.volume import storage_tls

CONF = zun.conf.CONF
NET = 'a0a0a0a0-0000-4000-8000-000000000001'
SHARE = 'b0b0b0b0-0000-4000-8000-000000000001'
OTHER = 'b0b0b0b0-0000-4000-8000-000000000002'
EXPORT = '192.0.2.1:/volumes/one'
MANILA = 'http://manila.example.org/v2'


PROJECT = 'p0p0p0p0-0000-4000-8000-000000000001'
SERVERS = '192.0.2.0/24'


class FakeNeutron(object):

    def __init__(self, log, size=3):
        self.log = log
        self.size = size
        self.ports = {}
        # The file servers' subnet, on a network of their own.
        self.server_subnet = {'id': 'servers', 'cidr': SERVERS,
                              'network_id': 'servernet'}
        self.subnets = {}
        self.router = []
        self.router_ports = [
            {'device_owner': 'network:router_interface',
             'network_id': 'servernet',
             'fixed_ips': [{'subnet_id': 'servers'}]},
            {'device_owner': 'network:router_gateway',
             'network_id': 'public',
             'fixed_ips': [{'subnet_id': 'public'}]}]
        self._numbers = itertools.count(1)

    def list_ports(self, **filters):
        if filters.get('device_id') == 'router':
            return {'ports': self.router_ports + [
                {'device_owner': 'network:router_interface',
                 'network_id': NET, 'fixed_ips': [{'subnet_id': subnet}]}
                for subnet in self.router]}
        return {'ports': [
            dict(port) for port in self.ports.values()
            if all(port.get(k) == v for k, v in filters.items())]}

    def create_port(self, body, admin=False):
        subnet = body['port']['fixed_ips'][0]['subnet_id']
        used = [p for p in self.ports.values()
                if p['fixed_ips'][0]['subnet_id'] == subnet]
        if len(used) >= self.size:
            raise n_exceptions.IpAddressGenerationFailureClient()
        number = next(self._numbers)
        prefix = self.subnets[subnet]['cidr'].rsplit('.', 1)[0]
        port = dict(body['port'], id='port-%d' % number, tags=[],
                    status='ACTIVE',
                    fixed_ips=[{'ip_address': '%s.%d' % (prefix,
                                                         len(used) + 2),
                                'subnet_id': subnet}])
        self.ports[port['id']] = port
        self.log.append(('port', subnet))
        return {'port': dict(port)}

    def update_port(self, port, body, admin=False):
        self.ports[port].update(body['port'])
        return {'port': dict(self.ports[port])}

    def delete_port(self, port, admin=False):
        self.log.append(('delete port', port))
        del self.ports[port]

    def list_subnets(self, **filters):
        return {'subnets': [
            dict(subnet) for subnet in self.subnets.values()
            if all(subnet.get(k) == v for k, v in filters.items())]}

    def show_subnet(self, subnet):
        if subnet == 'servers':
            return {'subnet': dict(self.server_subnet)}
        return {'subnet': dict(self.subnets[subnet])}

    def show_subnetpool(self, pool):
        return {'subnetpool': {'id': pool, 'ip_version': 4}}

    def create_subnet(self, body):
        # Neutron's own: the version is not taken from the pool.
        self.log.append(('version', body['subnet']['ip_version']))
        number = next(self._numbers)
        cidr = '10.9.%d.0/28' % number
        subnet = dict(body['subnet'], id='subnet-%d' % number, cidr=cidr,
                      gateway_ip='10.9.%d.1' % number, host_routes=[])
        self.subnets[subnet['id']] = subnet
        self.log.append(('subnet', cidr))
        return {'subnet': dict(subnet)}

    def update_subnet(self, subnet, body):
        self.subnets[subnet].update(body['subnet'])
        return {'subnet': dict(self.subnets[subnet])}

    def delete_subnet(self, subnet):
        if any(p['fixed_ips'][0]['subnet_id'] == subnet
               for p in self.ports.values()):
            raise n_exceptions.Conflict()
        self.log.append(('delete subnet', self.subnets[subnet]['cidr']))
        del self.subnets[subnet]

    def add_interface_router(self, router, body):
        self.router.append(body['subnet_id'])

    def remove_interface_router(self, router, body):
        self.router.remove(body['subnet_id'])


class FakeManila(object):
    """The share API, as the session sees it."""

    def __init__(self, log):
        self.log = log
        self.shares = {SHARE: [], OTHER: []}
        self.owners = {SHARE: PROJECT, OTHER: PROJECT}
        self.exports = {SHARE: [EXPORT], OTHER: ['192.0.2.1:/volumes/two']}
        self.stuck = False
        self.fail_next = False
        self._ids = itertools.count(1)

    @staticmethod
    def _answer(body, status=200):
        return mock.Mock(status_code=status, text=json.dumps(body),
                         json=lambda: body)

    def get(self, url, **kwargs):
        if '?' in url:
            project = url.split('project_id=')[1]
            return self._answer({'shares': [
                {'id': share} for share, owner in self.owners.items()
                if owner == project and share in self.shares]})
        if url.endswith('/export_locations'):
            share = url.split('/')[-2]
            return self._answer({'export_locations': [
                {'path': path} for path in self.exports[share]]})
        share = url.split('/')[-1]
        return self._answer({'share': {'id': share,
                                       'project_id': self.owners[share]}})

    def post(self, url, json=None, **kwargs):
        if '/share-access-rules/' in url:
            return self._certificate(url.split('/')[-2], json, kwargs)
        share = url.split('/')[-2]
        if share not in self.shares:
            return self._answer({'itemNotFound': {}}, status=404)
        return self._answer(self._act(share, json))

    def _certificate(self, rule_id, body, kwargs):
        """What the authority does: sign the key for whom the rule names."""
        self.log.append(('certificate', rule_id, kwargs['headers'][
            'X-OpenStack-Manila-API-Version']))
        if self.certificate_status:
            return self._answer({}, status=self.certificate_status)
        rule = [r for rules in self.shares.values() for r in rules
                if r['id'] == rule_id]
        if not rule:
            return self._answer({'itemNotFound': {}}, status=404)
        if rule[0]['state'] != 'active':
            return self._answer({'conflict': {}}, status=409)
        request = x509.load_pem_x509_csr(
            body['issue_certificate']['csr'].encode())
        key = self.sign_for or request.public_key()
        now = timeutils.utcnow(with_timezone=True)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'x')])
        cert = (x509.CertificateBuilder().subject_name(name)
                .issuer_name(name).public_key(key)
                .serial_number(x509.random_serial_number())
                .not_valid_before(now)
                .not_valid_after(now + datetime.timedelta(days=self.days))
                .add_extension(x509.SubjectAlternativeName([
                    x509.UniformResourceIdentifier(
                        self.names or rule[0]['access_to'][len('URI:'):])]),
                    False)
                .sign(self.authority, hashes.SHA256()))
        return self._answer({'certificate': {
            'access_id': rule_id, 'access_to': rule[0]['access_to'],
            'certificate': cert.public_bytes(
                serialization.Encoding.PEM).decode(),
            'ca_certificates': self.server_ca,
            'expires_at': cert.not_valid_after_utc.isoformat()}})

    authority = ec.generate_private_key(ec.SECP256R1())
    server_ca = 'whom to believe'
    sign_for = None
    names = None
    days = 90
    certificate_status = None

    def _act(self, share, body):
        rules = self.shares[share]
        if 'access_list' in body:
            return {'access_list': [dict(r) for r in rules]}
        if 'allow_access' in body:
            asked = body['allow_access']
            self.log.append(('allow', share, asked['access_to'],
                             asked['access_level']))
            state = 'error' if self.fail_next else 'active'
            self.fail_next = False
            rules.append(dict(asked, id=str(next(self._ids)), state=state))
            return {'access': rules[-1]}
        self.log.append(('deny', share))
        if not self.stuck:
            rules[:] = [r for r in rules
                        if r['id'] != body['deny_access']['access_id']]
        return {}


class _Base(base.TestCase):

    def setUp(self):
        super(_Base, self).setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.config(kata_direct_volumes_dir=os.path.join(self.root, 'kata'),
                    block_passthrough_source_dir=os.path.join(
                        self.root, 'sources'),
                    volume_dir=os.path.join(self.root, 'mnt'),
                    guest_volume_runtimes=['kata-qemu'],
                    storage_network=NET,
                    storage_security_groups=['sg-nfs'],
                    storage_subnet_pool='pool',
                    storage_subnet_prefixlen=28,
                    storage_router='router',
                    group='volume')
        self._patch(passthrough, '_set_immutable')
        self.log = []
        self.neutron = FakeNeutron(self.log)
        self._patch(storage_network, '_neutron', return_value=self.neutron)
        self.manila = FakeManila(self.log)
        self._patch(manila, '_session', return_value=self.manila)
        self._patch(manila, '_endpoint', return_value=MANILA)
        self._patch(manila.time, 'sleep')
        self.context.project_id = PROJECT
        self.capsule = self._capsule('capsule-1')
        self.nfs = volume_driver.NFS()

    @staticmethod
    def _capsule(uuid, project=PROJECT):
        return mock.Mock(uuid=uuid, host='node-1', project_id=project,
                         runtime='kata-qemu', cni_metadata=None)

    def _patch(self, target, name, **kwargs):
        patcher = mock.patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _volmap(self, uuid='m-1', share=SHARE, export=EXPORT,
                read_only=False, sub_path=None, **options):
        contents = dict(options, export=export, shareID=share)
        volmap = mock.Mock(uuid=uuid, read_only=read_only,
                           project_id=PROJECT,
                           volume_provider='nfs', sub_path=sub_path,
                           container_path='/data',
                           contents=json.dumps(contents))
        volmap.volume.uuid = 'v-' + uuid
        volmap.volume.contents = json.dumps(contents)
        return volmap


class PortTest(_Base):

    def _cidr(self, port):
        return self.neutron.subnets[
            port['fixed_ips'][0]['subnet_id']]['cidr']

    def test_the_port_is_the_platforms(self):
        port = storage_network.ensure_port(self.capsule)
        self.assertEqual(NET, port['network_id'])
        self.assertEqual(['sg-nfs'], port['security_groups'])
        self.assertTrue(port['port_security_enabled'])
        # Not what the sweeps and kubezun take for a tenant's port.
        self.assertNotEqual('compute:zun', port['device_owner'])
        # No project named: the service's own.
        self.assertNotIn('project_id', port)
        self.assertNotIn('tenant_id', port)

    def test_a_port_with_other_security_groups_is_not_used(self):
        # Neutron gives the project's default group to a port that names
        # none; that one lets everything out.
        create = self.neutron.create_port

        def with_default(body, admin=False):
            port = create(body)
            self.neutron.ports[port['port']['id']]['security_groups'] = [
                'default']
            return {'port': dict(self.neutron.ports[port['port']['id']])}

        self._patch(self.neutron, 'create_port', side_effect=with_default)
        self.assertRaises(exception.ZunException,
                          storage_network.ensure_port, self.capsule)
        self.assertEqual({}, self.neutron.ports)

    def test_a_subnet_of_the_projects_own(self):
        port = storage_network.ensure_port(self.capsule)
        subnet = self.neutron.subnets[port['fixed_ips'][0]['subnet_id']]
        self.assertEqual('zun-storage:' + PROJECT, subnet['name'])
        self.assertNotIn('tags', subnet)
        self.assertEqual('pool', subnet['subnetpool_id'])
        self.assertEqual(28, subnet['prefixlen'])
        self.assertFalse(subnet['enable_dhcp'])
        # Routed to the servers, and only to them.
        self.assertEqual([subnet['id']], self.neutron.router)
        self.assertEqual([{'destination': SERVERS,
                           'nexthop': subnet['gateway_ip']}],
                         subnet['host_routes'])

    def test_a_server_beyond_the_routers_gateway(self):
        # A fixed address the router reaches through its gateway, not on
        # any subnet of its own.
        self.config(storage_server_address='198.51.100.5', group='volume')
        port = storage_network.ensure_port(self.capsule)
        subnet = self.neutron.subnets[port['fixed_ips'][0]['subnet_id']]
        self.assertEqual(
            [SERVERS, '198.51.100.5/32'],
            [route['destination'] for route in subnet['host_routes']])

    def test_a_server_on_the_routers_subnet_needs_no_route_of_its_own(self):
        self.config(storage_server_address='192.0.2.9', group='volume')
        port = storage_network.ensure_port(self.capsule)
        subnet = self.neutron.subnets[port['fixed_ips'][0]['subnet_id']]
        self.assertEqual(
            [SERVERS],
            [route['destination'] for route in subnet['host_routes']])

    def test_capsules_of_a_project_share_its_subnet(self):
        first = storage_network.ensure_port(self.capsule)
        second = storage_network.ensure_port(self._capsule('capsule-2'))
        other = storage_network.ensure_port(
            self._capsule('capsule-3', project='someone-else'))
        self.assertEqual(self._cidr(first), self._cidr(second))
        self.assertNotEqual(self._cidr(first), self._cidr(other))

    def test_a_full_subnet_gets_a_sibling(self):
        ports = [storage_network.ensure_port(self._capsule('c-%d' % n))
                 for n in range(4)]
        cidrs = [self._cidr(port) for port in ports]
        self.assertEqual(1, len(set(cidrs[:3])))
        self.assertNotEqual(cidrs[0], cidrs[3])

    def test_a_subnet_that_cannot_be_routed_is_not_kept(self):
        self._patch(self.neutron, 'add_interface_router',
                    side_effect=RuntimeError('no router'))
        self.assertRaises(RuntimeError, storage_network.ensure_port,
                          self.capsule)
        self.assertEqual([], list(self.neutron.subnets))

    def test_a_rebuild_keeps_the_address(self):
        first = storage_network.ensure_port(self.capsule)
        again = storage_network.ensure_port(self.capsule)
        self.assertEqual(first['fixed_ips'], again['fixed_ips'])
        self.assertEqual(1, len(self.neutron.ports))

    def test_one_address_only(self):
        port = storage_network.ensure_port(self.capsule)
        port['fixed_ips'].append({'ip_address': '2001:db8::7',
                                  'subnet_id': 'x'})
        self.assertRaises(exception.ZunException, storage_network.grant,
                          self.context, port, SHARE)

    def test_granted_to_the_project_once(self):
        first = storage_network.ensure_port(self.capsule)
        second = storage_network.ensure_port(self._capsule('capsule-2'))
        storage_network.grant(self.context, first, SHARE)
        storage_network.grant(self.context, second, SHARE)
        self.assertEqual([('allow', SHARE, self._cidr(first), 'rw')],
                         [e for e in self.log if e[0] == 'allow'])

    def test_a_rule_in_error_is_asked_for_again(self):
        port = storage_network.ensure_port(self.capsule)
        self.manila.fail_next = True
        self.assertRaises(exception.ZunException, storage_network.grant,
                          self.context, port, SHARE)
        # The next capsule is not held up by it.
        storage_network.grant(self.context, port, SHARE)
        self.assertEqual(['active'],
                         [r['state'] for r in self.manila.shares[SHARE]])

    def test_release_changes_no_grant(self):
        port = storage_network.ensure_port(self.capsule)
        storage_network.grant(self.context, port, SHARE)
        del self.log[:]
        storage_network.release(self.capsule.uuid)
        self.assertEqual([('delete port', port['id'])], self.log)
        self.assertEqual(1, len(self.manila.shares[SHARE]))

    def test_the_sweep_lists_the_ports_first(self):
        def list_known():
            # Made meanwhile: not in the answer, and not to be touched.
            storage_network.ensure_port(self._capsule('new'))
            return set()

        port = storage_network.ensure_port(self.capsule)
        storage_network.reclaim(list_known, exists=lambda p: True)
        self.assertNotIn(port['id'], self.neutron.ports)
        self.assertEqual(1, len(self.neutron.ports))

    def test_the_sweep_leaves_what_is_in_use(self):
        port = storage_network.ensure_port(self.capsule)
        self.neutron.ports[port['id']]['status'] = 'DOWN'
        storage_network.reclaim(lambda: {self.capsule.uuid},
                                exists=lambda p: False)
        self.assertIn(port['id'], self.neutron.ports)
        self.assertEqual(1, len(self.neutron.subnets))

    def test_an_orphan_goes_whatever_its_status_or_host(self):
        # No host binding and ACTIVE: no node's list owns it, and a leaked
        # VM could hold it up -- it is the missing capsule that decides.
        port = storage_network.ensure_port(self.capsule)
        self.neutron.ports[port['id']].pop(consts.BINDING_HOST_ID, None)
        storage_network.reclaim(set, exists=lambda p: True)
        self.assertEqual({}, self.neutron.ports)

    def test_a_subnet_stays_while_its_project_does(self):
        port = storage_network.ensure_port(self.capsule)
        storage_network.grant(self.context, port, SHARE)
        storage_network.release(self.capsule.uuid)
        storage_network.reclaim(set, exists=lambda p: True)
        self.assertEqual(1, len(self.neutron.subnets))
        self.assertEqual(1, len(self.manila.shares[SHARE]))

    def test_a_subnet_goes_with_its_project_after_its_grants(self):
        port = storage_network.ensure_port(self.capsule)
        cidr = self._cidr(port)
        storage_network.grant(self.context, port, SHARE)
        storage_network.release(self.capsule.uuid)
        del self.log[:]
        storage_network.reclaim(set, exists=lambda p: False)
        self.assertEqual([('deny', SHARE), ('delete subnet', cidr)],
                         [e for e in self.log if e[0] != 'version'])
        self.assertEqual([], list(self.neutron.subnets))
        self.assertEqual([], self.neutron.router)

    def test_a_subnet_stays_while_a_grant_does(self):
        port = storage_network.ensure_port(self.capsule)
        storage_network.grant(self.context, port, SHARE)
        storage_network.release(self.capsule.uuid)
        self.manila.stuck = True
        clock = itertools.count(0, 10)
        self._patch(manila.time, 'time', side_effect=lambda: next(clock))
        storage_network.reclaim(set, exists=lambda p: False)
        self.assertEqual(1, len(self.neutron.subnets))
        # And goes with a later sweep, once Manila lets go.
        self.manila.stuck = False
        storage_network.reclaim(set, exists=lambda p: False)
        self.assertEqual([], list(self.neutron.subnets))

    def test_a_project_keystone_cannot_answer_for_is_kept(self):
        storage_network.ensure_port(self.capsule)
        storage_network.release(self.capsule.uuid)

        def exists(project):
            raise RuntimeError('keystone is down')

        storage_network.reclaim(set, exists=exists)
        self.assertEqual(1, len(self.neutron.subnets))

    def test_a_subnet_of_no_project_is_never_retired(self):
        self.neutron.subnets['other'] = {'id': 'other', 'name': 'other',
                                         'cidr': '10.8.0.0/24',
                                         'network_id': NET}
        storage_network.reclaim(set, exists=lambda p: False)
        self.assertEqual(['other'], list(self.neutron.subnets))


class VolumeTest(_Base):

    def _registration(self, source):
        path = os.path.join(passthrough.registration_dir(source),
                            passthrough.MOUNT_INFO)
        with open(path) as f:
            return json.load(f)

    def test_registered_for_the_vm(self):
        volmap = self._volmap(fsGroup=1000, sub_path='a/b', read_only=True)
        info = self._registration(self.nfs.guest_mount(self.context, volmap))
        self.assertEqual('nfs', info['volume-type'])
        self.assertEqual(EXPORT, info['device'])
        self.assertIn('addr=192.0.2.1', info['options'])
        # One mount for the capsule: read-only is each container's own.
        self.assertIn('rw', info['options'])
        self.assertEqual('1000', info['metadata']['fsGroup'])
        self.assertEqual('a/b', info['metadata']['subPath'])

    def test_the_server_is_elsewhere_on_the_storage_network(self):
        self.config(storage_server_address='198.51.100.5', group='volume')
        info = self._registration(
            self.nfs.guest_mount(self.context, self._volmap()))
        self.assertEqual('198.51.100.5:/volumes/one', info['device'])
        self.assertIn('addr=198.51.100.5', info['options'])

    def test_ipv6_export(self):
        info = self._registration(self.nfs.guest_mount(
            self.context, self._volmap(export='[2001:db8::1]:/x')))
        self.assertEqual('[2001:db8::1]:/x', info['device'])
        self.assertIn('addr=2001:db8::1', info['options'])

    def test_left_on_the_node_where_it_is_mounted(self):
        volmap = self._volmap()
        os.makedirs(os.path.join(self.root, 'mnt', volmap.volume.uuid))
        self.assertIsNone(self.nfs.guest_mount(self.context, volmap))

    def test_without_a_storage_network(self):
        self.config(storage_network=None, group='volume')
        self.assertIsNone(self.nfs.guest_mount(self.context, self._volmap()))

    def test_only_an_export_of_the_tenants_share(self):
        with mock.patch('zun.common.utils.execute') as execute:
            self.nfs.attach(self.context, self._volmap(), in_guest=True)
            for volmap in (self._volmap(export='192.0.2.1:/volumes/two'),
                           self._volmap(export='203.0.113.9:/volumes/one'),
                           self._volmap(share=None)):
                self.assertRaises(exception.VolumeNotPrepared,
                                  self.nfs.attach, self.context, volmap,
                                  in_guest=True)
            execute.assert_not_called()
        self.assertEqual([], self.log)

    def test_not_a_share_of_another_project(self):
        # Made public by its owner: visible, and still not to be granted to
        # this project's capsules.
        self.manila.owners[SHARE] = 'someone-else'
        self.assertRaises(exception.VolumeNotPrepared, self.nfs.attach,
                          self.context, self._volmap(), in_guest=True)

    def test_the_owners_own_rules_are_the_owners_affair(self):
        self.manila.shares[SHARE].append(
            {'id': '9', 'access_type': 'ip', 'access_to': '0.0.0.0/0'})
        self.nfs.attach(self.context, self._volmap(), in_guest=True)

    def test_detach_of_what_this_node_never_mounted(self):
        volmap = self._volmap()
        source = self.nfs.guest_mount(self.context, volmap)
        del self.manila.shares[SHARE]
        self.nfs.detach(self.context, volmap)
        self.assertFalse(os.path.exists(passthrough.registration_dir(source)))
        self.assertEqual([], self.log)


class _CapsuleBase(_Base):

    def setUp(self):
        super(_CapsuleBase, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.volume_drivers = {'nfs': self.nfs}
        init, main = mock.Mock(uuid='init'), mock.Mock(uuid='main')
        self.capsule.init_containers = [init]
        self.capsule.containers = [main]
        self.volmaps = {'init': [], 'main': []}
        self._patch(cri_driver.objects.VolumeMapping, 'list_by_container',
                    side_effect=lambda ctx, uuid: self.volmaps[uuid])

    def _sandbox_registration(self):
        with open(os.path.join(
                passthrough.registration_dir('/sandbox/capsule-1'),
                passthrough.MOUNT_INFO)) as f:
            return json.load(f)


class CapsuleTest(_CapsuleBase):

    def test_nothing_without_shares(self):
        self.assertIsNone(
            self.driver._prepare_shares(self.context, self.capsule))
        self.assertEqual({}, self.neutron.ports)

    def test_nothing_under_another_runtime(self):
        self.volmaps['main'] = [self._volmap()]
        self.capsule.runtime = 'runc'
        self.assertIsNone(
            self.driver._prepare_shares(self.context, self.capsule))
        self.assertEqual({}, self.neutron.ports)

    def test_a_plain_container_is_its_own_member(self):
        # The real object: it has neither of a capsule's two lists, and a
        # mock would make them up.
        container = objects.Container(
            self.context, uuid='plain', project_id='p', host='host1',
            runtime=self.capsule.runtime)
        self.volmaps['plain'] = []
        self.assertIsNone(
            self.driver._prepare_shares(self.context, container))
        self.volmaps['plain'] = [self._volmap()]
        port = self.driver._prepare_shares(self.context, container)
        self.assertIn(port['id'], self.neutron.ports)

    def test_mounted_with_the_sandbox(self):
        # Of the main container alone, and there before the init one runs.
        self.volmaps['main'] = [self._volmap()]
        port = self.driver._prepare_shares(self.context, self.capsule)
        self.assertIn(port['id'], self.neutron.ports)
        self.assertEqual([self.nfs.guest_mount(
            self.context, self.volmaps['main'][0])],
            self._sandbox_registration()['options'])

    def test_each_share_granted_once_read_write(self):
        self.volmaps['init'] = [
            self._volmap('a', read_only=True),
            self._volmap('b', share=OTHER, read_only=True,
                         export='192.0.2.1:/volumes/two')]
        self.volmaps['main'] = [self._volmap('c')]
        self.driver._prepare_shares(self.context, self.capsule)
        levels = {entry[1]: entry[3] for entry in self.log
                  if entry[0] == 'allow'}
        self.assertEqual({SHARE: 'rw', OTHER: 'rw'}, levels)

    def test_release(self):
        self.volmaps['main'] = [self._volmap()]
        self.driver._prepare_shares(self.context, self.capsule)
        self.driver._release_shares(self.capsule)
        self.assertEqual({}, self.neutron.ports)
        self.assertRaises(FileNotFoundError, self._sandbox_registration)

    def test_a_vm_that_will_not_go_keeps_its_address(self):
        self.volmaps['main'] = [self._volmap()]
        self.driver._prepare_shares(self.context, self.capsule)
        self.capsule.container_id = 'sandbox'
        self.capsule.addresses = {}
        self._patch(cri_driver.CriDriver, '_delete_sandbox',
                    side_effect=RuntimeError('stuck'))
        self.driver._undo_create(self.context, self.capsule)
        self.assertEqual(1, len(self.neutron.ports))


class _TlsBase(_CapsuleBase):

    def setUp(self):
        super(_TlsBase, self).setUp()
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'ca')])
        now = timeutils.utcnow(with_timezone=True)
        self.ca = (x509.CertificateBuilder().subject_name(name)
                   .issuer_name(name).public_key(key.public_key())
                   .serial_number(1).not_valid_before(now)
                   .not_valid_after(now + datetime.timedelta(days=1))
                   .add_extension(x509.BasicConstraints(True, None), True)
                   .sign(key, hashes.SHA256()))
        ca_cert = os.path.join(self.root, 'ca.pem')
        ca_key = os.path.join(self.root, 'ca.key')
        with open(ca_cert, 'wb') as f:
            f.write(self.ca.public_bytes(serialization.Encoding.PEM))
        with open(ca_key, 'wb') as f:
            f.write(key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()))
        self.config(storage_tls_ca_cert=ca_cert, storage_tls_ca_key=ca_key,
                    storage_tls_cert_days=7, storage_tls_renew_days=3,
                    group='volume')
        self.volmaps['main'] = [self._volmap()]


class TlsTest(_TlsBase):
    """The file server goes by the VM's certificate, not its address."""

    def _issued(self):
        metadata = self._sandbox_registration()['metadata']
        cert = x509.load_pem_x509_certificate(
            metadata[storage_tls.CERT].encode())
        key = serialization.load_pem_private_key(
            metadata[storage_tls.KEY].encode(), password=None)
        return metadata, cert, key

    def test_the_certificate_names_the_project_and_nothing_else(self):
        self.driver._prepare_shares(self.context, self.capsule)
        metadata, cert, key = self._issued()
        san = cert.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value
        self.assertEqual(
            ['urn:openstack:project:' + PROJECT],
            san.get_values_for_type(x509.UniformResourceIdentifier))
        self.assertEqual(1, len(san))
        # Signed by the authority, for the key that goes with it.
        cert.verify_directly_issued_by(self.ca)
        self.assertEqual(cert.public_key().public_numbers(),
                         key.public_key().public_numbers())
        # A client's, and no more: it cannot sign or stand for a server.
        self.assertFalse(cert.extensions.get_extension_for_class(
            x509.BasicConstraints).value.ca)
        self.assertEqual(
            [ExtendedKeyUsageOID.CLIENT_AUTH],
            list(cert.extensions.get_extension_for_class(
                x509.ExtendedKeyUsage).value))
        self.assertFalse(cert.extensions.get_extension_for_class(
            x509.KeyUsage).value.key_cert_sign)
        lifetime = cert.not_valid_after_utc - cert.not_valid_before_utc
        self.assertLessEqual(lifetime, datetime.timedelta(days=7, minutes=5))
        self.assertEqual(self.ca.public_bytes(serialization.Encoding.PEM),
                         metadata[storage_tls.CA].encode())

    def test_each_vm_has_a_key_of_its_own(self):
        self.driver._prepare_shares(self.context, self.capsule)
        first = self._issued()[2].private_numbers()
        self.driver._prepare_shares(self.context, self.capsule)
        self.assertNotEqual(first, self._issued()[2].private_numbers())

    def test_mounted_with_the_certificate(self):
        self.config(storage_server_port=12049, group='volume')
        self.driver._prepare_shares(self.context, self.capsule)
        with open(os.path.join(
                passthrough.registration_dir(
                    self._sandbox_registration()['options'][0]),
                passthrough.MOUNT_INFO)) as f:
            options = json.load(f)['options']
        self.assertIn('xprtsec=mtls', options)
        self.assertIn('port=12049', options)

    def test_the_address_is_granted_nothing(self):
        self.driver._prepare_shares(self.context, self.capsule)
        self.assertEqual([], [e for e in self.log if e[0] == 'allow'])

    def test_the_key_leaves_the_node_when_no_sandbox_is_asked_for(self):
        # What fails before the runtime is asked fails every attempt of a
        # rebuild: the key would stay for as long.
        path = os.path.join(
            passthrough.registration_dir('/sandbox/capsule-1'),
            passthrough.MOUNT_INFO)
        seen = []

        def fails(*args, **kwargs):
            with open(path) as f:
                seen.append('PRIVATE KEY' in f.read())
            raise exception.ZunException('no network')

        self.driver.runtime_stub = mock.Mock()
        with mock.patch.object(self.driver, '_write_cni_metadata',
                               side_effect=fails):
            self.assertRaises(exception.ZunException,
                              self.driver._create_pod_sandbox,
                              self.context, self.capsule, [])
        self.assertEqual([True], seen)
        with open(path) as f:
            self.assertNotIn('PRIVATE KEY', f.read())
        self.driver.runtime_stub.RunPodSandbox.assert_not_called()

    def test_the_key_is_for_root_only_and_leaves_the_node(self):
        self.driver._prepare_shares(self.context, self.capsule)
        path = os.path.join(
            passthrough.registration_dir('/sandbox/capsule-1'),
            passthrough.MOUNT_INFO)
        self.assertEqual(0o600, os.stat(path).st_mode & 0o777)
        with open(path) as f:
            self.assertIn('PRIVATE KEY', f.read())
        self.driver._forget_share_secrets(self.capsule)
        with open(path) as f:
            self.assertNotIn('PRIVATE KEY', f.read())
        registration = self._sandbox_registration()
        # What a new certificate for that key is asked with stays.
        self.assertEqual({storage_tls.REQUEST, storage_tls.EXPIRES},
                         set(registration['metadata']))
        # What the VM is to mount when it starts again is kept.
        self.assertEqual(1, len(registration['options']))

    def test_no_certificate_without_the_authority(self):
        self.config(storage_tls_ca_key=None, group='volume')
        self.driver._prepare_shares(self.context, self.capsule)
        self.assertEqual({}, self._sandbox_registration()['metadata'])
        self.assertEqual(1, len([e for e in self.log if e[0] == 'allow']))


class ManilaSignsTest(_CapsuleBase):
    """The authority is Manila's, and no key of it is on the node."""

    IDENTITY = 'urn:openstack:project:' + PROJECT

    def setUp(self):
        super(ManilaSignsTest, self).setUp()
        self.config(storage_tls=True, group='volume')
        self.volmaps['main'] = [self._volmap()]
        self.capsule.container_id = 'sandbox-1'
        patcher = mock.patch.object(cri_driver.guest_volume,
                                    'update_storage_tls')
        self.update = patcher.start()
        self.addCleanup(patcher.stop)

    def _metadata(self):
        return self._sandbox_registration()['metadata']

    def test_the_share_is_let_to_the_project_and_the_vm_certified(self):
        self.driver._prepare_shares(self.context, self.capsule)
        self.assertEqual(
            [('cert', 'URI:' + self.IDENTITY, 'rw', 'active')],
            [(r['access_type'], r['access_to'], r['access_level'],
              r['state']) for r in self.manila.shares[SHARE]])
        rule = self.manila.shares[SHARE][0]['id']
        self.assertIn(('certificate', rule, '2.100'), self.log)
        metadata = self._metadata()
        self.assertEqual('whom to believe', metadata[storage_tls.CA])
        self.assertEqual(rule, metadata[storage_tls.RULES])
        cert = x509.load_pem_x509_certificate(
            metadata[storage_tls.CERT].encode())
        key = serialization.load_pem_private_key(
            metadata[storage_tls.KEY].encode(), password=None)
        self.assertEqual(
            key.public_key().public_numbers(),
            cert.public_key().public_numbers())
        # Mounted by it.
        with open(os.path.join(
                passthrough.registration_dir(
                    self._sandbox_registration()['options'][0]),
                passthrough.MOUNT_INFO)) as f:
            self.assertIn('xprtsec=mtls', json.load(f)['options'])

    def test_the_second_vm_finds_the_rule(self):
        self.driver._prepare_shares(self.context, self.capsule)
        self.driver._prepare_shares(self.context, self.capsule)
        self.assertEqual(1, len(self.manila.shares[SHARE]))
        self.assertEqual(1, len([e for e in self.log if e[0] == 'allow']))

    # ⚠️ Whoever starts VMs for tenants tells these two apart word for
    # word: the first is tried again, the second is not.
    NOT_OBTAINED = 'The certificate for a shared volume could not be obtained'
    REFUSED = 'The certificate for a shared volume was refused'

    def _fails(self, sentence):
        e = self.assertRaises(exception.VolumeNotPrepared,
                              self.driver._prepare_shares,
                              self.context, self.capsule)
        self.assertEqual(sentence, str(e))
        self.assertEqual(sentence, reasons.for_tenant(e, 'fallback'))

    def test_a_rule_in_error_is_left_and_the_vm_not_started(self):
        self.manila.fail_next = True
        self._fails(self.NOT_OBTAINED)
        self.assertEqual([], [e for e in self.log if e[0] == 'deny'])
        self.assertEqual([], [e for e in self.log if e[0] == 'certificate'])

    def test_asked_again_when_manila_does_not_answer(self):
        self._patch(manila, '_session',
                    side_effect=IOError('http://192.0.2.1:8786 refused'))
        self._fails(self.NOT_OBTAINED)

    def test_asked_again_when_manila_is_unwell_or_the_rule_not_ready(self):
        # And when it says what nobody thought of: 418.
        for status in (401, 408, 409, 418, 429, 500, 503):
            self.manila.certificate_status = status
            self._fails(self.NOT_OBTAINED)

    def test_asked_again_when_the_token_ran_out(self):
        self.manila.certificate_status = 401
        self._fails(self.NOT_OBTAINED)

    def test_asked_again_when_there_were_too_many_requests(self):
        self.manila.certificate_status = 429
        self._fails(self.NOT_OBTAINED)

    def test_not_asked_again_when_manila_says_no(self):
        for status in (400, 403, 404, 501):
            self.manila.certificate_status = status
            self._fails(self.REFUSED)

    def test_a_certificate_for_another_key_is_not_passed_on(self):
        self.manila.sign_for = ec.generate_private_key(
            ec.SECP256R1()).public_key()
        self._fails(self.REFUSED)

    def test_a_certificate_naming_another_project_is_not_passed_on(self):
        self.manila.names = 'urn:openstack:project:someone-else'
        self._fails(self.REFUSED)

    def test_one_too_short_is_not_passed_on(self):
        self.manila.days = 30
        self._fails(self.REFUSED)

    def test_whom_to_believe_has_to_be_said_by_someone(self):
        self.manila.server_ca = None
        self._fails(self.REFUSED)

    def test_a_share_on_another_server_is_refused_and_asked_no_rule(self):
        self.config(storage_tls_export_hosts=['192.0.2.77'], group='volume')
        self._fails('A shared volume is on a file server that containers '
                    'cannot mount from')
        self.assertEqual([], [e for e in self.log if e[0] == 'allow'])

    def test_a_share_on_the_server_named_is_taken(self):
        self.config(storage_tls_export_hosts=[EXPORT.split(':')[0]],
                    group='volume')
        self.driver._prepare_shares(self.context, self.capsule)
        self.assertEqual(1, len(self.manila.shares[SHARE]))

    def _renewal_due(self):
        self.driver._prepare_shares(self.context, self.capsule)
        self.driver._forget_share_secrets(self.capsule)
        storage_network.update_sandbox_metadata('capsule-1', {
            storage_tls.EXPIRES: (
                timeutils.utcnow(with_timezone=True) +
                datetime.timedelta(days=2)).isoformat()})
        del self.log[:]

    def test_renewed_by_the_rule_with_the_service_s_own_credentials(self):
        self._renewal_due()
        contexts = []
        self._patch(manila, '_session',
                    side_effect=lambda c: contexts.append(c) or self.manila)
        left = self.driver.renew_share_certificate(self.capsule)
        self.assertGreater(left, datetime.timedelta(days=80))
        self.assertEqual(
            [('certificate', self.manila.shares[SHARE][0]['id'], '2.100')],
            self.log)
        self.assertTrue(all(c.is_admin for c in contexts))
        (sandbox, pem), _kw = self.update.call_args
        self.assertNotIn('PRIVATE KEY', pem)

    def test_renewed_by_another_rule_when_one_is_gone(self):
        self.volmaps['main'] = [
            self._volmap(),
            self._volmap(share=OTHER, uuid='m-2',
                         export='192.0.2.1:/volumes/two')]
        self._renewal_due()
        gone = sorted([SHARE, OTHER])[0]
        del self.manila.shares[gone][:]
        self.driver.renew_share_certificate(self.capsule)
        self.assertEqual(2, len(self.log))
        self.update.assert_called_once()

    def test_one_that_would_be_due_at_once_is_not_given(self):
        self._renewal_due()
        self.manila.days = 30
        self.assertRaises(exception.ZunException,
                          self.driver.renew_share_certificate, self.capsule)
        self.update.assert_not_called()


class RenewalTest(_TlsBase):
    """A VM gets a new certificate before the one it has runs out."""

    def setUp(self):
        super(RenewalTest, self).setUp()
        self.config(storage_tls_renew_days=3, group='volume')
        self.capsule.container_id = 'sandbox-1'
        self.driver._prepare_shares(self.context, self.capsule)
        self.first = x509.load_pem_x509_certificate(
            self._sandbox_registration()['metadata'][storage_tls.CERT]
            .encode())
        self.driver._forget_share_secrets(self.capsule)
        patcher = mock.patch.object(cri_driver.guest_volume,
                                    'update_storage_tls')
        self.update = patcher.start()
        self.addCleanup(patcher.stop)

    def _runs_out_in(self, **delta):
        expires = (timeutils.utcnow(with_timezone=True) +
                   datetime.timedelta(**delta)).isoformat()
        storage_network.update_sandbox_metadata(
            'capsule-1', {storage_tls.EXPIRES: expires})
        return expires

    def _key(self, cert):
        return cert.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)

    def test_left_alone_while_it_is_good(self):
        left = self.driver.renew_share_certificate(self.capsule)
        self.assertGreater(left, datetime.timedelta(days=6))
        self.update.assert_not_called()

    def test_a_new_one_for_the_key_the_vm_has(self):
        self._runs_out_in(days=2)
        left = self.driver.renew_share_certificate(self.capsule)
        self.assertGreater(left, datetime.timedelta(days=6))
        (sandbox, pem), _kw = self.update.call_args
        self.assertEqual('sandbox-1', sandbox)
        cert = x509.load_pem_x509_certificate(pem.encode())
        self.assertEqual(self._key(self.first), self._key(cert))
        self.assertNotEqual(self.first.serial_number, cert.serial_number)
        san = cert.extensions.get_extension_for_class(
            x509.SubjectAlternativeName).value
        self.assertEqual(
            ['urn:openstack:project:' + self.capsule.project_id],
            san.get_values_for_type(x509.UniformResourceIdentifier))
        # No key goes anywhere: the VM has it and the node does not.
        self.assertNotIn('PRIVATE KEY', pem)
        metadata = self._sandbox_registration()['metadata']
        self.assertEqual(cert.not_valid_after_utc.isoformat(),
                         metadata[storage_tls.EXPIRES])
        # And so it is not done again.
        self.update.reset_mock()
        self.driver.renew_share_certificate(self.capsule)
        self.update.assert_not_called()

    def test_tried_again_when_the_vm_did_not_take_it(self):
        expires = self._runs_out_in(days=2)
        self.update.side_effect = exception.ZunException('no answer')
        e = self.assertRaises(exception.ZunException,
                              self.driver.renew_share_certificate,
                              self.capsule)
        self.assertIn(expires, str(e))
        self.assertIn('capsule-1', str(e))
        self.assertEqual(
            expires,
            self._sandbox_registration()['metadata'][storage_tls.EXPIRES])

    def test_one_that_would_be_due_at_once_is_not_given(self):
        # The VM would present it, and one day be refused with it.
        self._runs_out_in(days=2)
        self.config(storage_tls_cert_days=2, group='volume')
        self.assertRaises(exception.ZunException,
                          self.driver.renew_share_certificate, self.capsule)
        self.update.assert_not_called()

    def test_nothing_for_a_capsule_without_a_certificate(self):
        storage_network.forget_sandbox_metadata('capsule-1')
        self.assertIsNone(self.driver.renew_share_certificate(self.capsule))
        self.update.assert_not_called()


class LinkTest(_TlsBase):
    """The VM's storage interface is a link of the node's, not a port."""

    def setUp(self):
        super(LinkTest, self).setUp()
        self.config(storage_network=None, storage_link_cidr='169.254.64.0/20',
                    storage_server_address='192.0.2.1', group='volume')

    def test_nothing_is_asked_of_neutron(self):
        vif = self.driver._prepare_shares(self.context, self.capsule)
        self.assertEqual({}, self.neutron.ports)
        self.assertEqual({}, self.neutron.subnets)
        self.assertEqual('VIFGeneric', type(vif).__name__)
        self.assertTrue(vif.active)
        self.assertTrue(vif.vif_name.startswith('zst'))
        self.assertLessEqual(len(vif.vif_name), 15)
        self.assertEqual(0, len(vif.network.subnets.objects))
        # And the VM still gets its certificate and what to mount.
        self.assertIn(storage_tls.KEY,
                      self._sandbox_registration()['metadata'])

    def test_refused_without_certificates(self):
        # Every capsule comes from the node's address.
        self.config(storage_tls_ca_key=None, group='volume')
        self.assertRaises(exception.VolumeNotPrepared,
                          self.driver._prepare_shares, self.context,
                          self.capsule)

    def test_refused_without_the_server_address(self):
        self.config(storage_server_address=None, group='volume')
        self.assertRaises(exception.VolumeNotPrepared,
                          self.driver._prepare_shares, self.context,
                          self.capsule)

    def test_release(self):
        self.driver._prepare_shares(self.context, self.capsule)
        self.driver._release_shares(self.capsule)
        self.assertRaises(FileNotFoundError, self._sandbox_registration)
        self.assertEqual([], [e for e in self.log if e[0] != 'show'])

    def test_a_pair_nobody_has(self):
        ip = ipaddress.ip_address
        self.assertEqual(('169.254.64.0', '169.254.64.1'),
                         link_binding.free_pair('169.254.64.0/20', set()))
        # Either address of a pair in use takes the pair.
        self.assertEqual(
            ('169.254.64.4', '169.254.64.5'),
            link_binding.free_pair('169.254.64.0/20',
                                   {ip('169.254.64.0'), ip('169.254.64.3'),
                                    ip('10.0.0.1')}))
        self.assertRaises(RuntimeError, link_binding.free_pair,
                          '169.254.64.0/31', {ip('169.254.64.1')})

    def test_the_node_lets_a_link_reach_the_server_only(self):
        rules = link_binding.ruleset('169.254.64.0/20', '192.0.2.1', 2049)
        forward = rules.split('chain forward')[1].split('}')[0]
        lines = [line.strip() for line in forward.splitlines() if 'zst' in
                 line]
        self.assertEqual([
            'iifname "zst*" ip daddr 192.0.2.1 tcp dport 2049 accept',
            'iifname "zst*" drop',
            'oifname "zst*" ct state established,related accept',
            'oifname "zst*" drop'], lines)
        # Not the node itself either.
        self.assertIn('iifname "zst*" drop',
                      rules.split('chain input')[1].split('}')[0])
        self.assertIn('ip saddr 169.254.64.0/20 oifname != "zst*" masquerade',
                      rules)

    def test_the_rules_hold_ipv6_as_well(self):
        # A table of the ip family would let the capsule at the node's
        # link-local address.
        rules = link_binding.ruleset('169.254.64.0/20', '192.0.2.1', 2049)
        self.assertIn('table inet zun_storage {', rules)
        self.assertNotIn('table ip zun_storage {', rules)
        # What a node that ran the ip table still has goes.
        self.assertIn('delete table ip zun_storage', rules)

    def test_a_forward_policy_of_drop_does_not_hold_the_link(self):
        forward = ('-P FORWARD DROP\n'
                   '-A FORWARD -j DOCKER-USER\n'
                   '-A FORWARD -j DOCKER-FORWARD\n')
        rules = link_binding.iptables_rules('192.0.2.1', 2049, forward)
        lines = rules.splitlines()
        self.assertEqual('*filter', lines[0])
        self.assertEqual('COMMIT', lines[-1])
        self.assertIn(':ZUN-STORAGE - [0:0]', lines)
        # Both ways, and to the server's NFS port only.
        self.assertIn('-A ZUN-STORAGE -i zst+ -d 192.0.2.1/32 -p tcp -m tcp '
                      '--dport 2049 -j ACCEPT', lines)
        self.assertIn('-A ZUN-STORAGE -o zst+ -m conntrack --ctstate '
                      'RELATED,ESTABLISHED -j ACCEPT', lines)
        self.assertEqual(2, len([line for line in lines
                                 if line.startswith('-A ZUN-STORAGE')]))
        # Ahead of what dockerd puts at the head.
        self.assertIn('-I FORWARD 1 -j ZUN-STORAGE', lines)
        self.assertNotIn('-D FORWARD -j ZUN-STORAGE', lines)

    def test_the_jump_goes_back_to_the_head(self):
        # dockerd puts its own jumps first each time it starts.
        forward = ('-P FORWARD DROP\n'
                   '-A FORWARD -j DOCKER-USER\n'
                   '-A FORWARD -j ZUN-STORAGE\n'
                   '-A FORWARD -j ZUN-STORAGE\n')
        lines = link_binding.iptables_rules(
            '192.0.2.1', 2049, forward).splitlines()
        moves = [line for line in lines if 'FORWARD' in line]
        self.assertEqual(['-D FORWARD -j ZUN-STORAGE',
                          '-D FORWARD -j ZUN-STORAGE',
                          '-I FORWARD 1 -j ZUN-STORAGE'], moves)

    def test_a_jump_at_the_head_is_left_alone(self):
        forward = ('-P FORWARD ACCEPT\n'
                   '-A FORWARD -j ZUN-STORAGE\n'
                   '-A FORWARD -j DOCKER-USER\n')
        lines = link_binding.iptables_rules(
            '192.0.2.1', 2049, forward).splitlines()
        self.assertEqual([], [line for line in lines if 'FORWARD' in line])
        # The chain itself is filled anew all the same: the server may have
        # changed.
        self.assertIn(':ZUN-STORAGE - [0:0]', lines)

    def _iptables(self, forwards, fail=()):
        """A node whose iptables back ends have these FORWARDs."""
        calls = []

        def execute(*cmd, **kwargs):
            calls.append((cmd, kwargs.get('process_input')))
            name = cmd[0]
            if name.endswith('-restore'):
                if name[:-len('-restore')] not in forwards:
                    raise FileNotFoundError(name)
                if fail and fail[0] == name:
                    fail.pop(0)
                    raise link_binding.processutils.ProcessExecutionError(
                        exit_code=1, cmd=name)
                return '', ''
            if name not in forwards:
                raise FileNotFoundError(name)
            return forwards[name], ''
        return calls, execute

    def _legacy(self, tables):
        path = os.path.join(tempfile.mkdtemp(), 'ip_tables_names')
        self.addCleanup(shutil.rmtree, os.path.dirname(path))
        with open(path, 'w') as f:
            f.write(tables)
        return path

    def _restored(self, calls):
        return [cmd[0] for cmd, _ in calls if cmd[0].endswith('-restore')]

    def test_both_back_ends_are_let_through(self):
        calls, execute = self._iptables({
            'iptables-nft': '-P FORWARD ACCEPT\n',
            'iptables-legacy': '-P FORWARD DROP\n'})
        link_binding.hold_forward_open('192.0.2.1', 2049, execute,
                                       self._legacy('filter\nnat\n'))
        self.assertEqual(['iptables-nft-restore', 'iptables-legacy-restore'],
                         self._restored(calls))

    def test_a_legacy_back_end_not_loaded_is_not_loaded(self):
        calls, execute = self._iptables({
            'iptables-nft': '-P FORWARD DROP\n',
            'iptables-legacy': '-P FORWARD ACCEPT\n'})
        link_binding.hold_forward_open('192.0.2.1', 2049, execute,
                                       self._legacy('nat\n'))
        self.assertNotIn('iptables-legacy', [cmd[0] for cmd, _ in calls])
        self.assertEqual(['iptables-nft-restore'], self._restored(calls))

    def test_an_iptables_that_does_not_say_its_back_end(self):
        calls, execute = self._iptables({'iptables': '-P FORWARD DROP\n'})
        link_binding.hold_forward_open('192.0.2.1', 2049, execute,
                                       self._legacy(''))
        self.assertEqual(['iptables-restore'], self._restored(calls))
        self.assertIn('-I FORWARD 1 -j ZUN-STORAGE', calls[-1][1])

    def test_no_iptables_is_told_not_passed_over(self):
        calls, execute = self._iptables({})
        link_binding._told.discard('none')
        with mock.patch.object(link_binding.LOG, 'warning') as warning:
            link_binding.hold_forward_open('192.0.2.1', 2049, execute,
                                           self._legacy(''))
            link_binding.hold_forward_open('192.0.2.1', 2049, execute,
                                           self._legacy(''))
        # Once, not every minute.
        self.assertEqual(1, warning.call_count)
        self.assertEqual([], self._restored(calls))

    def test_a_forward_changed_meanwhile_is_read_again(self):
        calls, execute = self._iptables(
            {'iptables-nft': '-P FORWARD DROP\n'},
            fail=['iptables-nft-restore'])
        link_binding.hold_forward_open('192.0.2.1', 2049, execute,
                                       self._legacy(''))
        self.assertEqual(['iptables-nft-restore', 'iptables-nft-restore'],
                         self._restored(calls))
        self.assertEqual(2, len([1 for cmd, _ in calls
                                 if cmd == ('iptables-nft', '-w', '-S',
                                            'FORWARD')]))

    def test_a_failure_stops_the_capsule_only_where_forward_drops(self):
        failing = ['iptables-nft-restore'] * 2
        calls, execute = self._iptables(
            {'iptables-nft': '-P FORWARD ACCEPT\n'}, fail=list(failing))
        with mock.patch.object(link_binding.LOG, 'warning') as warning:
            link_binding.hold_forward_open('192.0.2.1', 2049, execute,
                                           self._legacy(''))
        self.assertEqual(1, warning.call_count)

        calls, execute = self._iptables(
            {'iptables-nft': '-P FORWARD DROP\n'}, fail=list(failing))
        self.assertRaises(link_binding.processutils.ProcessExecutionError,
                          link_binding.hold_forward_open, '192.0.2.1', 2049,
                          execute, self._legacy(''))

    def test_connect_holds_forward_open(self):
        lock = os.path.join(tempfile.mkdtemp(), 'lock')
        self.addCleanup(shutil.rmtree, os.path.dirname(lock))
        with mock.patch.object(link_binding, '_connect'), \
                mock.patch.object(link_binding.processutils,
                                  'execute') as execute, \
                mock.patch.object(link_binding, 'LOCK', lock), \
                mock.patch.object(link_binding,
                                  'hold_forward_open') as hold:
            # What the privileged daemon runs.
            link_binding._connect_held(
                'zst0', 'fa:16:3e:00:00:01', 'eth9', '/run/netns/x',
                '169.254.64.0/20', '192.0.2.1', 2049, 1500, 50)
        self.assertEqual(('nft', '-f', '-'), execute.call_args[0])
        hold.assert_called_once_with('192.0.2.1', 2049, execute)

    def _lock_file(self):
        lock = os.path.join(tempfile.mkdtemp(), 'lock')
        self.addCleanup(shutil.rmtree, os.path.dirname(lock))
        return lock

    def _free(self, lock):
        with open(lock, 'w') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            fcntl.flock(f, fcntl.LOCK_UN)
            return True

    def test_a_forked_child_does_not_keep_the_lock(self):
        # pyroute2 forks to enter a namespace; the child has the lock's
        # open file for as long as it lives.
        lock = self._lock_file()
        children = []

        def connect(*args):
            pid = os.fork()
            if pid == 0:
                time.sleep(3)
                os._exit(0)
            children.append(pid)

        with mock.patch.object(link_binding, '_connect', connect), \
                mock.patch.object(link_binding, '_hold'), \
                mock.patch.object(link_binding, 'LOCK', lock):
            link_binding._connect_held(
                'zst0', 'fa:16:3e:00:00:01', 'eth9', '/run/netns/x',
                '169.254.64.0/20', '192.0.2.1', 2049, 1500, 50)
            free = self._free(lock)
        os.kill(children[0], 9)
        os.waitpid(children[0], 0)
        self.assertTrue(free)

    def test_the_rounds_do_not_wait_for_a_capsule_connecting(self):
        lock = self._lock_file()
        with mock.patch.object(link_binding, '_hold') as hold, \
                mock.patch.object(link_binding, 'LOCK', lock):
            with open(lock, 'w') as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                self.assertFalse(link_binding._hold_if_free(
                    '169.254.64.0/20', '192.0.2.1', 2049))
                self.assertFalse(hold.called)
                fcntl.flock(held, fcntl.LOCK_UN)
            self.assertTrue(link_binding._hold_if_free(
                '169.254.64.0/20', '192.0.2.1', 2049))
            hold.assert_called_once_with('169.254.64.0/20', '192.0.2.1', 2049)
            self.assertTrue(self._free(lock))

    def test_the_nodes_end_takes_no_ipv6_address(self):
        conf = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, conf)
        os.makedirs(os.path.join(conf, 'zst0'))
        link_binding.no_ipv6('zst0', conf)
        with open(os.path.join(conf, 'zst0', 'disable_ipv6')) as f:
            self.assertEqual('1', f.read())
        # An interface that is not there is not passed over in silence.
        self.assertRaises(FileNotFoundError, link_binding.no_ipv6, 'zst1',
                          conf)
        # A node without IPv6 has nothing to turn off.
        link_binding.no_ipv6('zst0', os.path.join(conf, 'none'))


class ReasonTest(base.TestCase):

    def test_kubezun_reads_this_one(self):
        error = Exception(
            'rpc error: failed to start sandbox "x": failed to create '
            'containerd task: create sandbox: could not mount the NFS '
            'export: failed to mount 192.0.2.1:/volumes/one')
        self.assertEqual('The NFS export could not be mounted',
                         reasons.for_tenant(error, 'other'))


class StorageRouteTest(base.TestCase):
    """A tenant may give its own network the file servers' prefix."""

    def setUp(self):
        super(StorageRouteTest, self).setUp()
        self.ipdb = mock.Mock()
        self.ipdb.interfaces = {'kata-stor0': {'index': 7},
                                'eth0': {'index': 2}}
        self.route = {'gateway': '10.9.1.1', 'cidr': SERVERS}

    def test_the_storage_routes_stand_apart(self):
        from zun.cni.binding import base as b_base
        self.assertEqual(
            {'gateway': '10.9.1.1', 'dst': SERVERS, 'oif': 7,
             'priority': b_base.STORAGE_ROUTE_METRIC},
            b_base._route('kata-stor0', self.ipdb, self.route))

    def test_the_pods_routes_unchanged(self):
        from zun.cni.binding import base as b_base
        self.assertEqual({'gateway': '10.9.1.1', 'dst': SERVERS},
                         b_base._route('eth0', self.ipdb, self.route))
