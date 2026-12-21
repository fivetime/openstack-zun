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

"""Tell the neighbours whose an address is now.

Neutron gives an address that was just freed to the next port. Those that
spoke to the one before still have its MAC for the address, and go on
sending there until their entry is probed: the first seconds of a new
sandbox, its connections from them time out (testbed, 2026-12-21: up to
half of the capsules started in a row could not reach a DNS server for
5-15 s). A gratuitous ARP, and for IPv6 an unsolicited neighbour
advertisement, replaces the entry at once -- what the CNI plugins of a
cluster do when they bring an interface up.

Sent from the sandbox's namespace with the interface's own MAC. A runtime
that hands the interface to a virtual machine afterwards keeps both, so
what was said stays true.
"""

import ipaddress
import socket
import struct
import threading
import time

from oslo_log import log as logging
from pyroute2 import netns as pyroute_netns

LOG = logging.getLogger(__name__)

#: Seconds after the interface is configured at which each address is
#: said. More than once: the first may leave before the network has the
#: port's flows in place, and is then lost without a sign.
AT = (0, 1, 3)

_ETH_ARP = 0x0806
_ETH_IPV6 = 0x86dd
_ALL_NODES = 'ff02::1'
_ALL_NODES_MAC = bytes.fromhex('333300000001')
_BROADCAST = b'\xff' * 6


def _mac(text):
    return bytes.fromhex(text.replace(':', '').replace('-', ''))


def _checksum(data):
    if len(data) % 2:
        data += b'\x00'
    total = sum(struct.unpack('!%dH' % (len(data) // 2), data))
    while total >> 16:
        total = (total & 0xffff) + (total >> 16)
    return ~total & 0xffff


def _arp(mac, address):
    mine = address.packed
    return (_BROADCAST + mac + struct.pack('!H', _ETH_ARP) +
            struct.pack('!HHBBH', 1, 0x0800, 6, 4, 1) +
            mac + mine + _BROADCAST + mine)


def _advertisement(mac, address):
    source = address.packed
    target = ipaddress.ip_address(_ALL_NODES).packed
    # Type 136, the override flag, the address, and the option that
    # carries the link-layer address it is at.
    body = (struct.pack('!BBHI', 136, 0, 0, 0x20000000) + source +
            b'\x02\x01' + mac)
    pseudo = source + target + struct.pack('!IxxxB', len(body),
                                           socket.IPPROTO_ICMPV6)
    body = body[:2] + struct.pack('!H', _checksum(pseudo + body)) + body[4:]
    header = struct.pack('!IHBB', 0x60000000, len(body),
                         socket.IPPROTO_ICMPV6, 255) + source + target
    return (_ALL_NODES_MAC + mac + struct.pack('!H', _ETH_IPV6) +
            header + body)


def frame_for(mac, address):
    """The frame that says `address` is at `mac`."""
    address = ipaddress.ip_address(address)
    if address.version == 4:
        return _arp(_mac(mac), address)
    return _advertisement(_mac(mac), address)


def _socket_in(netns, ifname):
    """A packet socket on the interface, opened inside the namespace.

    The socket stays in the namespace it was opened in, whichever the
    thread is in afterwards.
    """
    with open('/proc/thread-self/ns/net') as back:
        pyroute_netns.setns(netns)
        try:
            sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
            try:
                sock.bind((ifname, 0))
            except Exception:
                sock.close()
                raise
        finally:
            pyroute_netns.setns(back.fileno())
    return sock


def _say(netns, ifname, mac, ips):
    try:
        sock = _socket_in(netns, ifname)
    except Exception as e:
        LOG.warning('Could not announce %(ips)s on %(ifname)s: %(err)s',
                    {'ips': ips, 'ifname': ifname, 'err': e})
        return
    try:
        frames = [frame_for(mac, ip) for ip in ips]
        said = 0
        for at in AT:
            time.sleep(at - said)
            said = at
            for frame in frames:
                sock.send(frame)
    except Exception as e:
        # The sandbox was taken down meanwhile, or its interface was.
        LOG.debug('Stopped announcing %(ips)s on %(ifname)s: %(err)s',
                  {'ips': ips, 'ifname': ifname, 'err': e})
    finally:
        sock.close()


def addresses(netns, ifname, mac, ips, wait=False):
    """Announce that `ips` are at `mac`, on `ifname` in `netns`.

    ⚠️ Never raises and does not hold the caller up: the sandbox is made
    whether or not the neighbours were told.
    """
    if not ips or not mac:
        return
    thread = threading.Thread(target=_say, args=(netns, ifname, mac, ips),
                              name='announce-%s' % ifname, daemon=True)
    thread.start()
    if wait:
        thread.join()
