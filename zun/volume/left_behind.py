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

"""What a host still has connected of volumes that were moved from it.

Only what a move says this host had: the name of an image on a device
does not make the device this service's, on a host that others map
volumes on as well. And only a device nothing has open -- the kernel
refuses to unmap one that is, so a volume in use here, by anyone, stays.
"""

import os

from oslo_log import log as logging

from zun.common import utils
import zun.conf
from zun import objects
from zun.volume import at_start

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

RBD_DEVICES = '/sys/bus/rbd/devices'


def _mapped():
    """(device, pool, image) of every RBD image mapped on this host."""
    found = []
    try:
        numbers = os.listdir(RBD_DEVICES)
    except OSError:
        # No RBD on this host.
        return found
    for number in numbers:
        said = {}
        try:
            for key in ('pool', 'name', 'current_snap'):
                with open(os.path.join(RBD_DEVICES, number, key)) as f:
                    said[key] = f.read().strip()
        except OSError:
            # Unmapped while it was read.
            continue
        if said['current_snap'] != '-':
            continue
        found.append(('/dev/rbd%s' % number, said['pool'], said['name']))
    return found


def _mounted():
    """(device, path) of everything mounted on this host."""
    with open('/proc/mounts') as f:
        return [tuple(line.split()[:2]) for line in f
                if len(line.split()) > 1]


def _held_here(context, host, volume_id):
    """Whether a container on this host has the volume connected now.

    Moved back since, or attached by another: the device is theirs.
    """
    return any(
        volmap.host == host and not at_start.waiting(volmap)
        for volmap in objects.VolumeMapping.list_by_cinder_volume(
            context, volume_id))


def _disconnect(device, mounts):
    """Unmap one device; False when it has to stay."""
    volume_dir = CONF.volume.volume_dir.rstrip('/')
    at = [path for source, path in mounts if source == device]
    if any(os.path.dirname(path) != volume_dir for path in at):
        LOG.warning('%(device)s is mounted at %(at)s, which is not where '
                    'this service mounts: left as it is',
                    {'device': device, 'at': at})
        return False
    try:
        for path in at:
            utils.execute('umount', path, run_as_root=True)
        utils.execute('rbd', 'unmap', device, run_as_root=True)
    except Exception as e:
        LOG.warning('%(device)s could not be disconnected: %(err)s',
                    {'device': device, 'err': e})
        return False
    return True


def let_go(context, host, volumes):
    """Disconnect what `volumes` says this host had; how many are left.

    volumes: what moves from this host kept, each the volume, the kind of
    its connection and the name its backend knows it by.
    """
    left = 0
    looked_at = set()
    devices = mounts = None
    for one in volumes:
        volume_id = one.get('volume')
        if not volume_id or volume_id in looked_at:
            continue
        looked_at.add(volume_id)
        if _held_here(context, host, volume_id):
            continue
        if (one.get('type') or '').lower() != 'rbd' or not one.get('name'):
            # Not kept out for it: nothing here knows how to look, and a
            # host that could never say it is clean would wait for a
            # person.
            LOG.warning('Volume %(volume)s was moved from this host and '
                        'its connection, of kind %(type)s, is not looked '
                        'for here',
                        {'volume': volume_id, 'type': one.get('type')})
            continue
        if devices is None:
            devices = _mapped()
            mounts = _mounted()
        for device, pool, image in devices:
            if '%s/%s' % (pool, image) != one['name']:
                continue
            if _disconnect(device, mounts):
                LOG.info('Volume %(volume)s was moved from this host: '
                         '%(device)s is disconnected',
                         {'volume': volume_id, 'device': device})
            else:
                left += 1
    return left
