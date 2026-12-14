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

"""The storage interface of a capsule's VM as a link of the node's own.

The alternative to a port on ``storage_network``: nothing is asked of
Neutron, whatever the number of capsules. See zun.cni.binding.storage_link
for what the node does with it.
"""

import ipaddress
import random

from os_vif.objects import network as osv_network
from os_vif.objects import subnet as osv_subnet
from os_vif.objects import vif as osv_vif

from zun.common import exception
from zun.common.i18n import _
import zun.conf
from zun.volume import storage_tls

CONF = zun.conf.CONF

# Linux takes 15 characters; see HOST_IFNAME_GLOB in the binding.
HOST_IFNAME = 'zst%s'


def enabled():
    return bool(CONF.volume.storage_link_cidr)


def check():
    """Refuse a configuration that would let capsules at each other's files.

    Every capsule reaches the server from the node's address: a server that
    went by the address would take them all for one.
    """
    if not storage_tls.enabled():
        raise exception.VolumeNotPrepared(_(
            'storage_link_cidr needs storage_tls_ca_cert and '
            'storage_tls_ca_key'))
    try:
        ipaddress.ip_address(CONF.volume.storage_server_address or '')
    except ValueError:
        raise exception.VolumeNotPrepared(_(
            'storage_link_cidr needs storage_server_address, an address'))


def vif(capsule):
    """What the CNI daemon is to make the capsule's storage interface of."""
    check()
    mac = 'fa:16:3e:%02x:%02x:%02x' % tuple(
        random.randrange(256) for _i in range(3))
    return osv_vif.VIFGeneric(
        id=capsule.uuid,
        address=mac,
        vif_name=HOST_IFNAME % capsule.uuid.replace('-', '')[:12],
        plugin='noop',
        active=True,
        has_traffic_filtering=False,
        preserve_on_delete=False,
        network=osv_network.Network(
            id=capsule.uuid,
            mtu=CONF.volume.storage_link_mtu,
            subnets=osv_subnet.SubnetList(objects=[])))
