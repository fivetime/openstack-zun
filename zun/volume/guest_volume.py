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

"""Volumes of a capsule that live inside its Kata VM.

A directory shared into a VM costs the node for what is in it: the process
that shares it holds a descriptor and kernel memory for every file the VM
has looked at, whatever the size of the VM. A tenant who writes a few
hundred thousand small files takes from the node what none of their limits
count. So nothing a container can fill is shared. A scratch directory on
disk is an image of a fixed size, given to the VM as a block device; one in
memory is a tmpfs the VM mounts itself. A Cinder volume is connected here and
given to the VM as the device it is.

Each mount -- one volume in one container -- has a registration of its own,
found by the runtime under the bind source of that mount (see
zun.volume.passthrough, and guest_volume.rs in the Kata fork). The volume
is mounted once in the VM and every container binds from there, so one that
mounts it read-only leaves the others able to write.

⚠️ A runtime that does not know these registrations is not told apart from
one that does: it would take the disk for a volume of one container's own.
Only [volume]guest_volume_runtimes says which is which.
"""

import http.client
import json
import os
import shutil
import socket
import tempfile

from oslo_log import log as logging
from oslo_utils import units

from zun.common import exception
from zun.common.i18n import _
from zun.common import utils
import zun.conf
from zun.volume import passthrough

LOG = logging.getLogger(__name__)
CONF = zun.conf.CONF

IMAGE = 'disk.img'
# The directory of the image's filesystem that is the volume. Not its root:
# a scratch directory is empty when it is made, and the root of an ext4
# filesystem has a lost+found in it, which a database asked to initialise
# there refuses.
DATA = 'data'

TMPFS_TYPE = 'tmpfs'
NFS_TYPE = 'nfs'


def sources_dir(volume_uuid):
    return os.path.join(CONF.volume.block_passthrough_source_dir,
                        '%s.mounts' % volume_uuid)


def source_path(volume_uuid, mapping_uuid):
    """The bind source that names this mount to the Kata runtime."""
    return os.path.join(sources_dir(volume_uuid), mapping_uuid)


def _register(volume_uuid, mapping_uuid, info, sub_path=None):
    metadata = dict(info.get('metadata') or {})
    metadata['sharedInPod'] = 'true'
    if sub_path:
        metadata['subPath'] = sub_path
    source = source_path(volume_uuid, mapping_uuid)
    passthrough.write_registration(source, dict(info, metadata=metadata))
    return source


def register_disk(volume_uuid, mapping_uuid, image, sub_path=None):
    """Mount the image's data directory, or a directory inside that."""
    return _register(volume_uuid, mapping_uuid, {
        'volume-type': passthrough.VOLUME_TYPE,
        'device': image,
        'fstype': 'ext4',
        'options': ['rw'],
    }, sub_path=os.path.join(DATA, sub_path) if sub_path else DATA)


def register_tmpfs(volume_uuid, mapping_uuid, mode, size=None, sub_path=None):
    """A tmpfs of the VM's, bounded by its memory if by nothing else."""
    options = ['mode=%o' % mode]
    if size:
        options.append('size=%d' % size)
    return _register(volume_uuid, mapping_uuid, {
        'volume-type': TMPFS_TYPE,
        'device': volume_uuid,
        'fstype': 'tmpfs',
        'options': options,
    }, sub_path=sub_path)


def register_device(volume_uuid, mapping_uuid, devpath, fstype,
                    fs_group=None, sub_path=None, qos=None):
    """Mount a connected block volume, or a directory inside it.

    ``qos`` (passthrough.qos_metadata) limits the device.

    ⚠️ The device is always given to the VM writable. It is plugged and
    mounted once for all of the capsule, and a container whose mount is
    read-only has that in its own bind: said here, the first container to
    start would decide it for the others.
    """
    metadata = {'zun.volume_uuid': volume_uuid, 'zun.device_link': devpath}
    if fs_group:
        metadata['fsGroup'] = str(fs_group)
    # The same on every mount of the capsule: the runtime plugs the device
    # once, and refuses a second mount that names other limits.
    metadata.update(qos or {})
    return _register(volume_uuid, mapping_uuid, {
        'volume-type': passthrough.VOLUME_TYPE,
        'device': passthrough.block_device(devpath),
        'fstype': fstype,
        'options': ['rw'],
        'metadata': metadata,
    }, sub_path=sub_path)


def register_nfs(volume_uuid, mapping_uuid, export, address, fs_group=None,
                 sub_path=None, options=()):
    """An export the VM mounts itself (see zun.volume.storage_network).

    ⚠️ Mounted writable whatever this container's mount is, as a device is:
    the others bind from the same one.
    """
    metadata = {}
    if fs_group:
        metadata['fsGroup'] = str(fs_group)
    return _register(volume_uuid, mapping_uuid, {
        'volume-type': NFS_TYPE,
        'device': export,
        'fstype': 'nfs4',
        # mount(2) takes the address from here: there is no mount.nfs in the
        # VM to look the server up.
        'options': ['rw', 'vers=4.2', 'proto=tcp', 'hard',
                    'addr=%s' % address] + list(options),
        'metadata': metadata,
    }, sub_path=sub_path)


def is_registered(volume_uuid, mapping_uuid):
    return os.path.exists(os.path.join(
        passthrough.registration_dir(source_path(volume_uuid, mapping_uuid)),
        passthrough.MOUNT_INFO))


class _UnixHTTPConnection(http.client.HTTPConnection):

    def __init__(self, path, timeout):
        super(_UnixHTTPConnection, self).__init__('localhost',
                                                  timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def grow(sandbox_id, volume_uuid, mapping_uuid, size):
    """Have the VM take up a device that has grown to at least `size`.

    The node sees a larger device and can do no more: the filesystem is the
    VM's to grow. The runtime tells the VM the new size and has its agent
    grow the filesystem, mounted as it is.
    """
    path = os.path.join(CONF.volume.kata_sandboxes_dir, sandbox_id or '',
                        'shim-monitor.sock')
    body = json.dumps({
        'volume_guest_path': source_path(volume_uuid, mapping_uuid),
        'size': size})
    conn = _UnixHTTPConnection(path, timeout=60)
    try:
        conn.request('POST', '/direct-volume/resize', body=body,
                     headers={'Content-Type': 'application/json'})
        response = conn.getresponse()
        said = response.read().decode(errors='replace')
        if response.status != 200:
            raise exception.ZunException(_(
                'The VM did not take up the new size of volume %(vol)s: '
                '%(said)s') % {'vol': volume_uuid, 'said': said[:500]})
    except (OSError, http.client.HTTPException) as e:
        raise exception.ZunException(_(
            'The VM could not be told of the new size of volume %(vol)s: '
            '%(e)s') % {'vol': volume_uuid, 'e': e})
    finally:
        conn.close()


def update_storage_tls(sandbox_id, cert, ca=''):
    """Give the VM a new client certificate for its network storage.

    For the key it has: see zun.volume.storage_tls. Raises if the VM did not
    take it, and then still has the old one.
    """
    path = os.path.join(CONF.volume.kata_sandboxes_dir, sandbox_id or '',
                        'shim-monitor.sock')
    conn = _UnixHTTPConnection(path, timeout=60)
    try:
        conn.request('POST', '/storage-tls',
                     body=json.dumps({'cert': cert, 'ca': ca}),
                     headers={'Content-Type': 'application/json'})
        response = conn.getresponse()
        said = response.read().decode(errors='replace')
        if response.status != 200:
            raise exception.ZunException(_(
                'The VM did not take the new certificate: %(status)s '
                '%(said)s') % {'status': response.status, 'said': said[:500]})
    except (OSError, http.client.HTTPException) as e:
        raise exception.ZunException(_(
            'The VM could not be given the new certificate: %s') % e)
    finally:
        conn.close()


def unregister(volume_uuid):
    """Forget every mount of the volume."""
    directory = sources_dir(volume_uuid)
    try:
        mounts = os.listdir(directory)
    except FileNotFoundError:
        return
    for mapping_uuid in mounts:
        passthrough.remove_registration(os.path.join(directory, mapping_uuid))
    shutil.rmtree(directory, ignore_errors=True)


def image_size(limit):
    """The size of an image that can hold `limit` bytes of files.

    The filesystem's own structures come out of the image: a journal of up
    to a gibibyte less, and the inode tables at a sixty-fourth of it.
    """
    overhead = 8 * units.Mi + min(limit // 8, units.Gi) + limit // 64
    size = limit + overhead
    return (size + units.Mi - 1) // units.Mi * units.Mi


def make_image(directory, size, mode):
    """Make the image in `directory`, which must not exist.

    The directory appears with the finished image in it or not at all, so
    one that is there without an image is known to be something else: a
    scratch directory from before this, with a tenant's files in it.
    """
    parent = os.path.dirname(directory)
    os.makedirs(parent, exist_ok=True)
    work = tempfile.mkdtemp(prefix='.%s.' % os.path.basename(directory),
                            dir=parent)
    try:
        template = os.path.join(work, 'root')
        data = os.path.join(template, DATA)
        os.makedirs(data)
        os.chmod(data, mode)
        image = os.path.join(work, IMAGE)
        with open(image, 'wb') as f:
            os.truncate(f.fileno(), size)
        os.chmod(image, 0o600)
        # ⚠️ Without assume_storage_prezeroed the VM's kernel writes out
        # every inode table in the background, a sixty-fourth of the size in
        # zeros for each scratch directory, used or not. A hole reads as
        # zeros already.
        utils.execute('mkfs.ext4', '-q', '-F', '-m', '0', '-E',
                      'assume_storage_prezeroed=1', '-d', template, image)
        shutil.rmtree(template)
        os.rename(work, directory)
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return os.path.join(directory, IMAGE)
