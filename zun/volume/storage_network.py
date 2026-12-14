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

"""How the VM of a capsule reaches the file servers of its shares.

A share mounted on the node costs the node memory for every file in it, and
the file server sees the node where it should see a capsule. So the VM mounts
it, over an interface on a network of the platform's. The capsule gets a port
there, in the platform's project: the tenant neither sees it nor can change
it. The guest keeps the interface out of the containers' reach (see
storage_network.rs in the Kata fork), but that is not what isolates tenants.
A tenant who owns their VM outright has the port, and what holds then is that
the port sends from no address but its own, that its security group lets it
reach the file server alone, and that Manila grants a share to the addresses
of its project.

A project has subnets of its own on the network, carved from
``storage_subnet_pool`` and joined to the file servers' network by
``storage_router``; every storage port of its capsules is on one of them.
The share is granted to the subnet, once, by the tenant: any capsule of the
project may mount any share of the project, as any machine of it may reach
any server of it. Making and deleting a capsule changes no access rule.

⚠️ An address outlives nothing it was granted. A subnet given to another
project would bring the last one's shares with it. So a subnet goes only
with its project, after every grant to it has.
"""

import ipaddress
import json
import os
import socket

from keystoneauth1 import exceptions as ks_exceptions
from neutronclient.common import exceptions as n_exceptions
from oslo_log import log as logging
from oslo_utils import excutils

from zun.common import clients
from zun.common import consts
from zun.common import context as zun_context
from zun.common import exception
from zun.common.i18n import _
import zun.conf
from zun.network import neutron
from zun.volume import manila
from zun.volume import passthrough

LOG = logging.getLogger(__name__)
CONF = zun.conf.CONF

DEVICE_OWNER = 'compute:zun-storage'
# The guest tells the interface by the start of its name.
IFNAME = 'kata-stor0'
# A project's subnet is named for it, at once: there is never a moment when
# it has no owner. (Neutron takes no tags when a subnet is made.)
SUBNET_NAME = 'zun-storage:'
SANDBOX_TYPE = 'sandbox'


def configured():
    """There is a way for VMs to reach the file server themselves."""
    return bool(CONF.volume.storage_network or
                CONF.volume.storage_link_cidr)


def enabled(runtime):
    return bool(configured() and
                runtime in CONF.volume.guest_volume_runtimes)


def _neutron():
    # The service's own credentials, whoever the capsule is being made for.
    return neutron.NeutronAPI(zun_context.get_admin_context())


def _ports(api, **filters):
    return api.list_ports(device_owner=DEVICE_OWNER,
                          network_id=CONF.volume.storage_network,
                          **filters)['ports']


def _project_of(subnet):
    name = subnet.get('name') or ''
    if name.startswith(SUBNET_NAME):
        return name[len(SUBNET_NAME):]
    return None


def _subnets(api):
    return api.list_subnets(
        network_id=CONF.volume.storage_network)['subnets']


def ensure_port(capsule):
    """The capsule's port on the storage network, made if it has none.

    One that is there is used again: a capsule whose VM is rebuilt keeps its
    address. A new one goes on a subnet of the capsule's project, on a new
    one when those it has are full.
    """
    api = _neutron()
    for port in _ports(api, device_id=capsule.uuid):
        if port.get(consts.BINDING_HOST_ID) != capsule.host:
            port = api.update_port(port['id'], {'port': {
                consts.BINDING_HOST_ID: capsule.host}})['port']
        return port
    for subnet in _subnets(api):
        if _project_of(subnet) != capsule.project_id:
            continue
        try:
            return _create_port(api, capsule, subnet['id'])
        except n_exceptions.IpAddressGenerationFailureClient:
            continue
    subnet = _new_subnet(api, capsule.project_id)
    return _create_port(api, capsule, subnet['id'])


def _create_port(api, capsule, subnet_id):
    body = {
        'network_id': CONF.volume.storage_network,
        'fixed_ips': [{'subnet_id': subnet_id}],
        'device_id': capsule.uuid,
        'device_owner': DEVICE_OWNER,
        consts.BINDING_HOST_ID: capsule.host,
        'name': 'zun-storage',
        'port_security_enabled': True,
        'security_groups': list(CONF.volume.storage_security_groups),
    }
    port = api.create_port({'port': body})['port']
    # The security group is all that keeps the port from the rest of the
    # network. One Neutron added (the project's default lets everything
    # out, and its members in) or one missing is not a port to hand on.
    if (sorted(port.get('security_groups') or []) !=
            sorted(CONF.volume.storage_security_groups) or
            not port.get('port_security_enabled', True)):
        api.delete_port(port['id'])
        raise exception.ZunException(_(
            'storage port %(port)s came with security groups %(groups)s, '
            'not those of storage_security_groups')
            % {'port': port['id'], 'groups': port.get('security_groups')})
    return port


def _new_subnet(api, project_id):
    """A subnet of the project's, routed to the file servers.

    Named for its project as it is made, so that none is ever without its
    owner. Its
    capsules reach the servers' subnets -- those on the network that belong
    to no project -- through its gateway, which is the router's.
    """
    if not (CONF.volume.storage_subnet_pool and CONF.volume.storage_router):
        raise exception.ZunException(_(
            'storage_network needs storage_subnet_pool and storage_router'))
    servers = _server_subnets(api)
    pool = api.show_subnetpool(
        CONF.volume.storage_subnet_pool)['subnetpool']
    subnet = api.create_subnet({'subnet': {
        'network_id': CONF.volume.storage_network,
        'subnetpool_id': pool['id'],
        'ip_version': pool['ip_version'],
        'prefixlen': CONF.volume.storage_subnet_prefixlen,
        'enable_dhcp': False,
        'name': SUBNET_NAME + project_id,
    }})['subnet']
    try:
        subnet = api.update_subnet(subnet['id'], {'subnet': {
            'host_routes': [{'destination': cidr,
                             'nexthop': subnet['gateway_ip']}
                            for cidr in servers]}})['subnet']
        api.add_interface_router(CONF.volume.storage_router,
                                 {'subnet_id': subnet['id']})
    except Exception:
        with excutils.save_and_reraise_exception():
            api.delete_subnet(subnet['id'])
    LOG.info('Storage subnet %(cidr)s for project %(project)s',
             {'cidr': subnet['cidr'], 'project': project_id})
    return subnet


ROUTER_INTERFACES = ('network:router_interface',
                     'network:router_interface_distributed',
                     'network:ha_router_replicated_interface')


def _server_subnets(api):
    """Where a project's subnet routes to through the router.

    The router's subnets on other networks than the storage network --
    Neutron has every subnet of a network come from one pool, so the file
    servers are on another -- and ``storage_server_address``, which may be
    beyond the router's gateway rather than on any of its subnets.
    """
    ids = set()
    for port in api.list_ports(device_id=CONF.volume.storage_router)['ports']:
        if (port.get('device_owner') in ROUTER_INTERFACES and
                port.get('network_id') != CONF.volume.storage_network):
            ids.update(ip['subnet_id'] for ip in port.get('fixed_ips') or [])
    destinations = {api.show_subnet(subnet)['subnet']['cidr']
                    for subnet in ids}
    try:
        server = ipaddress.ip_address(CONF.volume.storage_server_address)
    except ValueError:
        server = None
    if server is not None and not any(
            server in ipaddress.ip_network(cidr) for cidr in destinations):
        destinations.add(str(ipaddress.ip_network(server)))
    return sorted(destinations)


def _cidr(api, port):
    """The subnet the file server sees the port in.

    ⚠️ One address only: a grant names its subnet, and the guest would
    choose between two.
    """
    fixed_ips = port.get('fixed_ips') or []
    if len(fixed_ips) != 1:
        raise exception.ZunException(_(
            'port %(port)s has %(count)d addresses on the storage network, '
            'which must give it exactly one')
            % {'port': port['id'], 'count': len(fixed_ips)})
    return api.show_subnet(fixed_ips[0]['subnet_id'])['subnet']['cidr']


def grant(context, port, share_id):
    """Let the port's project mount a share of the tenant's.

    With the request's own token: what Manila refuses the tenant, this does
    not do for them. One rule for the project's subnet, there already for
    every capsule but its first. Read-write: a capsule that mounts it
    read-only mounts it so in its VM, and the project's other capsules may
    write it anyway. A rebuild has no token, and comes to a grant that is
    there.
    """
    manila.grant(context, share_id, _cidr(_neutron(), port))


def release(capsule_uuid):
    """Delete the capsule's storage port. Its grant is its project's."""
    api = _neutron()
    for port in _ports(api, device_id=capsule_uuid):
        try:
            api.delete_port(port['id'])
        except n_exceptions.PortNotFoundClient:
            pass


def project_exists(project_id):
    """False only when Keystone says the project is not there."""
    keystone = clients.OpenStackClients(
        zun_context.get_admin_context()).keystone()
    try:
        keystone.client.projects.get(project_id)
    except ks_exceptions.NotFound:
        return False
    return True


def reclaim(list_known, exists=project_exists):
    """Delete the storage ports of capsules that are gone, and the subnets
    of projects that are.

    A port is keyed by nothing but its capsule: not the node (an orphan can
    lose its host binding) and not its status (a leaked VM can hold it
    ACTIVE). Idempotent, so every node may run it.

    ⚠️ The ports are listed first. One made while this runs belongs to a
    capsule that the list of capsules must then have. A subnet goes only
    when it has no port left and its project none at all: no capsule can be
    made for it while this runs.
    """
    if not CONF.volume.storage_network:
        return
    api = _neutron()
    ports = _ports(api)
    known = list_known() if ports else set()
    used = set()
    for port in ports:
        if port.get('device_id') in known:
            used.update(ip['subnet_id'] for ip in port.get('fixed_ips') or [])
            continue
        LOG.info('Deleting storage port %(port)s of capsule %(capsule)s, '
                 'which is gone', {'port': port['id'],
                                   'capsule': port.get('device_id')})
        try:
            api.delete_port(port['id'])
        except n_exceptions.PortNotFoundClient:
            pass
        except Exception as e:
            LOG.warning('Could not delete storage port %(port)s; trying '
                        'again later: %(err)s', {'port': port['id'], 'err': e})
            used.update(ip['subnet_id'] for ip in port.get('fixed_ips') or [])
    for subnet in _subnets(api):
        project = _project_of(subnet)
        if project is None or subnet['id'] in used:
            continue
        try:
            if exists(project):
                continue
            _retire_subnet(api, subnet, project)
        except Exception as e:
            LOG.warning('Could not retire storage subnet %(cidr)s of '
                        'project %(project)s; trying again later: %(err)s',
                        {'cidr': subnet['cidr'], 'project': project,
                         'err': e})


def _retire_subnet(api, subnet, project):
    """Withdraw every grant to the subnet, then give it back to the pool."""
    admin = zun_context.get_admin_context()
    for share_id in manila.shares_of(admin, project):
        manila.revoke(admin, share_id, subnet['cidr'], wait=True)
    try:
        api.remove_interface_router(CONF.volume.storage_router,
                                    {'subnet_id': subnet['id']})
    except n_exceptions.NotFound:
        pass
    api.delete_subnet(subnet['id'])
    LOG.info('Storage subnet %(cidr)s of deleted project %(project)s given '
             'back', {'cidr': subnet['cidr'], 'project': project})


def server_address(export):
    """The server's host in the export, and the address to mount it from."""
    if export.startswith('['):
        host = export[1:].split(']', 1)[0]
    else:
        host = export.split(':', 1)[0]
    address = CONF.volume.storage_server_address or host
    try:
        return host, str(ipaddress.ip_address(address))
    except ValueError:
        pass
    try:
        found = socket.getaddrinfo(address, 2049, type=socket.SOCK_STREAM)
        return host, found[0][4][0]
    except OSError as e:
        LOG.error('Could not resolve the file server %(server)s: %(err)s',
                  {'server': address, 'err': e})
        raise exception.VolumeNotPrepared(_(
            'The NFS export could not be mounted'))


def _sandbox_registration(capsule_uuid):
    # Not a bind source: the runtime asks for it by the uid of the pod.
    return passthrough.registration_dir('/%s/%s' % (SANDBOX_TYPE,
                                                    capsule_uuid))


def register_sandbox(capsule_uuid, sources, metadata=None):
    """Have the VM mount these as it starts, before any container runs.

    metadata: what the VM needs to do so and no container is to have, such
    as its client certificate (see zun.volume.storage_tls). It is read as
    the VM starts; registering again without it takes it off the node.
    """
    directory = _sandbox_registration(capsule_uuid)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    passthrough.write_mount_info(directory, {
        'volume-type': SANDBOX_TYPE,
        'device': '',
        'fstype': '',
        'options': sources,
        'metadata': metadata or {},
    })


def _read_registration(capsule_uuid):
    directory = _sandbox_registration(capsule_uuid)
    try:
        with open(os.path.join(directory, passthrough.MOUNT_INFO)) as f:
            return directory, json.load(f)
    except FileNotFoundError:
        return directory, None


def sandbox_metadata(capsule_uuid):
    """What is kept with the sandbox's registration; {} if it has none."""
    info = _read_registration(capsule_uuid)[1]
    return (info or {}).get('metadata') or {}


def forget_sandbox_metadata(capsule_uuid, keep=()):
    """Keep what the sandbox mounts, drop what only its start needed.

    keep: the keys of what is no secret and has a use later.
    """
    directory, info = _read_registration(capsule_uuid)
    if info is None:
        return
    metadata = info.get('metadata') or {}
    kept = {key: metadata[key] for key in keep if key in metadata}
    if kept != metadata:
        passthrough.write_mount_info(directory, dict(info, metadata=kept))


def update_sandbox_metadata(capsule_uuid, changes):
    directory, info = _read_registration(capsule_uuid)
    if info is None:
        raise exception.ZunException(_(
            'Capsule %s has no sandbox registration') % capsule_uuid)
    metadata = dict(info.get('metadata') or {}, **changes)
    passthrough.write_mount_info(directory, dict(info, metadata=metadata))


def unregister_sandbox(capsule_uuid):
    passthrough.remove_directory(_sandbox_registration(capsule_uuid))
