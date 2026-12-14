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

"""A capsule's way to the file server that is the node's, not Neutron's.

A veth pair: one end in the capsule, where the VM takes it for its storage
interface, the other on the node. The node lets what comes from it reach the
file server's NFS port and nothing else, the node included, and sends it on
from its own address. The server therefore cannot tell capsules apart by
address, and is to go by their certificates (see zun.volume.storage_tls).

Nothing of this is in Neutron or in a database: the pair goes with the
capsule's namespace, and the addresses in use are those on the node's
interfaces.
"""

import contextlib
import fcntl
import ipaddress
import os

from oslo_concurrency import processutils
from oslo_log import log

from zun.cni.binding import base as b_base
from zun.common import privileged
import zun.conf

CONF = zun.conf.CONF
LOG = log.getLogger(__name__)

LOCK = '/run/zun-storage-link.lock'
# The node's ends are told by the start of their name (volume.storage_link).
HOST_IFNAME_GLOB = 'zst*'
TABLE = 'zun_storage'


def ruleset(link_cidr, server, port):
    """What the node does with packets from the capsules' storage links."""
    # ⚠️ inet, not ip: a table of the ip family sees no IPv6 packet, and the
    # node's end of a link would answer on its link-local address with every
    # port the node listens on. The table of the ip family is what an earlier
    # version of this left behind.
    return '''table ip %(table)s
delete table ip %(table)s
table inet %(table)s
delete table inet %(table)s
table inet %(table)s {
    chain forward {
        type filter hook forward priority -10; policy accept;
        iifname "%(glob)s" ip daddr %(server)s tcp dport %(port)d accept
        iifname "%(glob)s" drop
        oifname "%(glob)s" ct state established,related accept
        oifname "%(glob)s" drop
    }
    chain input {
        type filter hook input priority -10; policy accept;
        iifname "%(glob)s" drop
    }
    chain postrouting {
        type nat hook postrouting priority 100; policy accept;
        ip saddr %(cidr)s oifname != "%(glob)s" masquerade
    }
}
''' % {'table': TABLE, 'glob': HOST_IFNAME_GLOB, 'cidr': link_cidr,
       'server': server, 'port': port}


# ⚠️ The table above accepts and drops for itself alone. A packet goes on
# to every other chain at the hook, and the filter table of iptables drops
# what is forwarded when its policy is DROP: dockerd sets that when it is
# the one to turn forwarding on, and so may anything else. The file server
# was then out of reach of every capsule, the mounts already made included.
# What the table lets through is let through there as well, from a chain
# of this node's own at the head of FORWARD -- of each of iptables' two
# back ends, which keep a FORWARD each, and either drops what its own does.
IPTABLES_CHAIN = 'ZUN-STORAGE'
# The legacy back end is asked only where its filter table is there:
# listing it would load it.
LEGACY_TABLES = '/proc/net/ip_tables_names'
_told = set()


def iptables_rules(server, port, forward):
    """Input for iptables-restore --noflush, given `iptables -S FORWARD`.

    One transaction: the chain is filled anew, and the jump to it goes to
    the head of FORWARD, any other jumps to it out. A jump already alone at
    the head stays where it is.
    """
    rules = [line.strip() for line in forward.splitlines()
             if line.startswith('-A FORWARD ')]
    jump = '-A FORWARD -j %s' % IPTABLES_CHAIN
    links = HOST_IFNAME_GLOB.replace('*', '+')
    chain = [':%s - [0:0]' % IPTABLES_CHAIN,
             '-A %s -i %s -d %s/32 -p tcp -m tcp --dport %d -j ACCEPT' % (
                 IPTABLES_CHAIN, links, server, port),
             '-A %s -o %s -m conntrack --ctstate RELATED,ESTABLISHED '
             '-j ACCEPT' % (IPTABLES_CHAIN, links)]
    if rules[:1] == [jump] and rules.count(jump) == 1:
        moves = []
    else:
        moves = (['-D FORWARD -j %s' % IPTABLES_CHAIN] * rules.count(jump) +
                 ['-I FORWARD 1 -j %s' % IPTABLES_CHAIN])
    return '\n'.join(['*filter'] + chain + moves + ['COMMIT', ''])


def _drops(forward):
    return '-P FORWARD DROP' in forward.splitlines()


def _forward_of(name, execute):
    forward, _ = execute(name, '-w', '-S', 'FORWARD')
    return forward


def _backends(execute, legacy_tables):
    """Each iptables of the node, with its FORWARD as `-S` gives it."""
    names = ['iptables-nft']
    try:
        with open(legacy_tables) as f:
            if 'filter' in f.read().split():
                names.append('iptables-legacy')
    except FileNotFoundError:
        pass
    found = []
    for name in names:
        try:
            found.append((name, _forward_of(name, execute)))
        except FileNotFoundError:
            pass
    if not found:
        # One that does not say which back end it is.
        try:
            found.append(('iptables', _forward_of('iptables', execute)))
        except FileNotFoundError:
            pass
    return found


def hold_forward_open(server, port, execute=processutils.execute,
                      legacy_tables=LEGACY_TABLES):
    """Let the links through every iptables FORWARD of the node.

    Raises where a FORWARD that drops could not be got past. Where it
    accepts anyway, that is only told: a capsule is not to fail to start
    for want of a rule that changes nothing.
    """
    backends = _backends(execute, legacy_tables)
    if not backends:
        if 'none' not in _told:
            _told.add('none')
            LOG.warning('No iptables here to let the storage links through: '
                        'were forwarded packets dropped, capsules could not '
                        'reach the file server')
        return
    for name, forward in backends:
        try:
            _restore(name, server, port, forward, execute)
        except (processutils.ProcessExecutionError, OSError) as exc:
            if _drops(forward):
                raise
            LOG.warning('Storage links not let through FORWARD of %(name)s, '
                        'which accepts all the same: %(exc)s',
                        {'name': name, 'exc': exc})


def _restore(name, server, port, forward, execute):
    try:
        execute(name + '-restore', '-w', '--noflush',
                process_input=iptables_rules(server, port, forward))
    except processutils.ProcessExecutionError:
        # FORWARD may have changed between reading and writing it, and a
        # jump to delete was gone: once more, as it is now.
        execute(name + '-restore', '-w', '--noflush',
                process_input=iptables_rules(server, port,
                                             _forward_of(name, execute)))


def no_ipv6(ifname, conf='/proc/sys/net/ipv6/conf'):
    """Keep the node's end of a link from taking an IPv6 address at all.

    The rules already drop what comes from it. This is for the day they are
    not there: no address, nothing of the node to reach.
    """
    try:
        with open(os.path.join(conf, ifname, 'disable_ipv6'), 'w') as f:
            f.write('1')
    except FileNotFoundError:
        if os.path.isdir(conf):
            raise
        # A node without IPv6 has nothing to turn off.


def free_pair(link_cidr, used):
    """The first two addresses of the range that are a /31 nobody has."""
    network = ipaddress.ip_network(link_cidr)
    for pair in network.subnets(new_prefix=31):
        if not any(address in used for address in pair):
            return str(pair[0]), str(pair[1])
    raise RuntimeError('no address left in %s for a storage link' % link_cidr)


def _addresses(ipdb):
    used = set()
    for name in list(ipdb.interfaces.keys()):
        if not isinstance(name, str):
            continue
        for address, _prefixlen in ipdb.interfaces[name].ipaddr:
            try:
                used.add(ipaddress.ip_address(address))
            except ValueError:
                pass
    return used


@privileged.cni.entrypoint
def connect(host_ifname, mac, ifname, netns, link_cidr, server, port, mtu,
            metric):
    _connect_held(host_ifname, mac, ifname, netns, link_cidr, server, port,
                  mtu, metric)


@contextlib.contextmanager
def _locked(wait=True):
    """The node's lock on its storage links, or None if not had at once.

    ⚠️ Let go of in so many words, not by closing the file: pyroute2
    forks to enter a namespace, the child has the same open file, and the
    lock was held for as long as that child lived -- past the end of the
    connection, into the next capsule's.
    """
    with open(LOCK, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield None
            return
        try:
            yield lock
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _connect_held(host_ifname, mac, ifname, netns, link_cidr, server, port,
                  mtu, metric):
    # Two capsules starting together would take the same pair.
    with _locked():
        _connect(host_ifname, mac, ifname, netns, link_cidr, server, mtu,
                 metric)
        # Every time: whatever removed the rules, a capsule is not to start
        # onto a link that is not held to the file server.
        _hold(link_cidr, server, port)


@privileged.cni.entrypoint
def hold(link_cidr, server, port):
    """Hold the links already there to the file server.

    For capsules that run on: what a node's rules were changed to since
    they started, or what they started without, is put right here.
    """
    return _hold_if_free(link_cidr, server, port)


def _hold_if_free(link_cidr, server, port):
    # Not waited for: a capsule connecting has it, and puts the rules right
    # itself. Next round will do.
    with _locked(wait=False) as lock:
        if lock is None:
            return False
        _hold(link_cidr, server, port)
        return True


def _hold(link_cidr, server, port, execute=None):
    execute = execute or processutils.execute
    execute('nft', '-f', '-', process_input=ruleset(link_cidr, server, port))
    hold_forward_open(server, port, execute)


def _connect(host_ifname, mac, ifname, netns, link_cidr, server, mtu,
             metric):
    with b_base.get_ipdb() as h_ipdb:
        if host_ifname in h_ipdb.interfaces:
            with h_ipdb.interfaces[host_ifname] as h_iface:
                h_iface.remove()
    with b_base.get_ipdb() as h_ipdb:
        host, capsule = free_pair(link_cidr, _addresses(h_ipdb))

    with b_base.get_ipdb(netns) as c_ipdb:
        with c_ipdb.create(ifname=ifname, peer=host_ifname,
                           kind='veth') as c_iface:
            c_iface.mtu = mtu
            c_iface.address = mac
            c_iface.add_ip('%s/31' % capsule)
            c_iface.up()
        with c_ipdb.interfaces[host_ifname] as h_iface:
            h_iface.net_ns_pid = os.getpid()

    # Before it is up: an interface takes its link-local address as it
    # comes up, and has the defaults of this namespace since it came here.
    no_ipv6(host_ifname)
    with b_base.get_ipdb() as h_ipdb:
        with h_ipdb.interfaces[host_ifname] as h_iface:
            h_iface.mtu = mtu
            h_iface.add_ip('%s/31' % host)
            h_iface.up()

    with b_base.get_ipdb(netns) as c_ipdb:
        # Only the file server: the capsule's own routes are the tenant's.
        c_ipdb.routes.add(dst='%s/32' % server, gateway=host,
                          oif=c_ipdb.interfaces[ifname]['index'],
                          priority=metric).commit()
    LOG.info('Storage link %(host_if)s: %(capsule)s to %(server)s through '
             '%(host)s', {'host_if': host_ifname, 'capsule': capsule,
                          'server': server, 'host': host})


class StorageLinkDriver(b_base.BaseBindingDriver):
    # Its addresses are the node's to give, not the VIF's to carry.
    configures_l3 = True

    def connect(self, vif, ifname, netns, container_id):
        connect(vif.vif_name, str(vif.address), ifname, netns,
                CONF.volume.storage_link_cidr,
                CONF.volume.storage_server_address,
                CONF.volume.storage_server_port or 2049,
                vif.network.mtu or 1500, b_base.STORAGE_ROUTE_METRIC)

    def disconnect(self, vif, ifname, netns, container_id):
        # The pair goes with the capsule's namespace.
        pass
