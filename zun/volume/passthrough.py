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

"""Cinder volumes handed to a Kata VM as block devices.

The node connects the volume and never mounts it. A Kata runtime looks every
bind mount's source up under its direct-volumes directory; finding a
registration there, it plugs the device the registration names into the VM,
and the agent in the VM mounts it. The node's kernel never parses the
filesystem on the volume -- which the tenant controls, and could have
written from anywhere -- and the IO skips the shared filesystem a bind mount
would have gone through.

⚠️ Everything here fails closed. A registration the runtime does not find
is not an error to it: it shares the bind source into the VM instead, an
empty directory where the volume should be, and the workload writes to the
node. So the bind source is made where a reboot removes it (dockerd refuses
a container whose source is missing), a registration is written again before
every start, and a device that is not the volume's is refused rather than
registered.
"""

import base64
import fcntl
import json
import os
import shutil
import stat
import struct
import time

from oslo_log import log as logging

from zun.common import exception
from zun.common.i18n import _
from zun.common import utils
import zun.conf

LOG = logging.getLogger(__name__)
CONF = zun.conf.CONF

MOUNT_INFO = 'mountInfo.json'
# runtime-rs takes only this type for a block device (rawblock_volume.rs);
# anything else is refused there, which at least fails closed.
VOLUME_TYPE = 'directvol'
# Front-end QoS of a volume goes to the runtime in the registration's
# metadata, one key a limit, with libvirt's names in bytes or operations per
# second; the Kata Containers fork makes them the limits of that one device
# (runtime-rs device/driver/volume_qos.rs). It refuses a key it does not
# know, so only these are written.
QOS_PREFIX = 'io.katacontainers.volume.qos.'
QOS_KEYS = (
    'total_bytes_sec', 'read_bytes_sec', 'write_bytes_sec',
    'total_iops_sec', 'read_iops_sec', 'write_iops_sec',
    'total_bytes_sec_max', 'read_bytes_sec_max', 'write_bytes_sec_max',
    'total_iops_sec_max', 'read_iops_sec_max', 'write_iops_sec_max',
    'size_iops_sec',
)
# QEMU's THROTTLE_VALUE_MAX: the runtime refuses more.
QOS_VALUE_MAX = 10 ** 15

# linux/fs.h. The flags are a long to the ioctl and an int to the kernel.
_FS_IOC_GETFLAGS = 0x80086601
_FS_IOC_SETFLAGS = 0x40086602
_FS_IMMUTABLE_FL = 0x00000010


def source_path(volume_uuid):
    """The bind source that names this volume to the Kata runtime."""
    return os.path.join(CONF.volume.block_passthrough_source_dir, volume_uuid)


def registration_dir(source):
    # The runtime joins the URL-safe base64 of the source, padding kept, to
    # its root (kata-types mount.rs join_path).
    encoded = base64.urlsafe_b64encode(source.encode()).decode()
    return os.path.join(CONF.volume.kata_direct_volumes_dir, encoded)


def _mount_info_path(volume_uuid):
    return os.path.join(registration_dir(source_path(volume_uuid)),
                        MOUNT_INFO)


def block_device(devpath):
    """The device node a connection path resolves to, checked to be one.

    os-brick hands back a link named for the volume (/dev/rbd/<pool>/<image>
    for krbd). The link is the volume's identity; the node it points at is
    renumbered whenever the volume is connected again, so it is resolved on
    every registration and never remembered.
    """
    real = os.path.realpath(devpath)
    try:
        mode = os.stat(real).st_mode
    except OSError as e:
        raise exception.VolumeNotPrepared(_(
            'device %(dev)s of the volume is not there: %(e)s') %
            {'dev': devpath, 'e': e})
    if not stat.S_ISBLK(mode):
        raise exception.VolumeNotPrepared(_(
            '%s is not a block device') % devpath)
    return real


def has_signature(device):
    """Whether anything at all is written on the device.

    Two probes, either is enough to refuse: blkid's low-level probe knows
    filesystems, RAID members, LUKS, and partition tables; wipefs lists every
    signature it would erase. blkid exits 2 when it finds nothing.
    """
    out, _err = utils.execute('blkid', '-p', device, run_as_root=True,
                              check_exit_code=[0, 2])
    if out.strip():
        return True
    out, _err = utils.execute('wipefs', '--no-act', device,
                              run_as_root=True)
    return bool(out.strip())


def format_if_blank(device, fstype):
    """Make a filesystem on a device that has nothing on it.

    Only on a volume's first attach to a container. The node writes the
    filesystem and does not mount it, so nothing the tenant wrote is parsed
    here. A device with any signature is left alone -- a filesystem of
    another kind, an encrypted volume, a create retried after a crash that
    finds the filesystem it made the first time -- and must not be erased.
    """
    if has_signature(device):
        return False
    LOG.info('Making a %(fs)s filesystem on blank volume device %(dev)s',
             {'fs': fstype, 'dev': device})
    utils.execute('mkfs', '-t', fstype, '-F', device, run_as_root=True)
    return True


def _device_number(device):
    rdev = os.stat(device).st_rdev
    return '%d:%d' % (os.major(rdev), os.minor(rdev))


def _write_atomically(path, payload):
    tmp = path + '.tmp'
    # For root only: a registration may carry a key (see storage_tls).
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _set_immutable(path, immutable):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        buf = fcntl.ioctl(fd, _FS_IOC_GETFLAGS, struct.pack('l', 0))
        flags = struct.unpack('l', buf)[0]
        wanted = (flags | _FS_IMMUTABLE_FL if immutable
                  else flags & ~_FS_IMMUTABLE_FL)
        if wanted != flags:
            fcntl.ioctl(fd, _FS_IOC_SETFLAGS, struct.pack('l', wanted))
    finally:
        os.close(fd)


def _seal(source):
    """Let nothing be written into a bind source.

    ⚠️ The source stands for the volume and holds nothing. dockerd does not
    know that: `docker cp` to a path on the volume, or to one that a link
    in the container points there, it resolves to this directory on the
    node -- memory, on tmpfs, and none of it the tenant's quota. Immutable,
    the directory refuses that whichever way the path was reached. A
    filesystem that cannot do it leaves the path check in the container
    driver as the only guard, which is said and not hidden.
    """
    try:
        _set_immutable(source, True)
    except OSError as e:
        LOG.warning('Bind source %(source)s could not be made immutable '
                    '(%(e)s); a copy into the container that reaches it '
                    'writes to the node', {'source': source, 'e': e})


def make_source(volume_uuid):
    """The bind source alone, for a volume that is attached at the start.

    dockerd wants it to be there when the container is created. Nothing is
    registered, so a container started on it would have an empty directory;
    the attach that comes before every start is what makes it the volume.
    """
    source = source_path(volume_uuid)
    os.makedirs(source, mode=0o700, exist_ok=True)
    _seal(source)
    return source


def write_registration(source, info):
    """Make a bind source and say what the Kata runtime finds under it."""
    directory = registration_dir(source)
    os.makedirs(source, mode=0o700, exist_ok=True)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    _seal(source)
    write_mount_info(directory, info)


def write_mount_info(directory, info):
    _write_atomically(os.path.join(directory, MOUNT_INFO),
                      json.dumps(info, sort_keys=True))


def remove_directory(directory):
    shutil.rmtree(directory, ignore_errors=True)


def qos_metadata(connection_info):
    """The registration metadata that limits a volume as Cinder asks.

    Cinder gives a volume type's front-end QoS (consumer ``front-end`` or
    ``both``) in the connection data as ``qos_specs``, with any ``*_per_gb``
    already worked out for the volume's size. As Nova's libvirt driver, the
    keys libvirt knows are taken and the others passed over -- a runtime
    given one it does not know would refuse the volume. A value that is not
    a positive whole number is refused here: run without it, the volume
    would have no limit at all.

    ``connection_info`` is the attachment's, as a dict or as the JSON a
    volume mapping keeps; nothing, or no specs, is no limit.
    """
    if not connection_info:
        return {}
    if isinstance(connection_info, str):
        connection_info = json.loads(connection_info)
    specs = (connection_info.get('data') or {}).get('qos_specs')
    if not specs:
        return {}
    if not isinstance(specs, dict):
        LOG.warning('QoS specs of a volume are not a mapping, so not '
                    'applied: %s', specs)
        return {}
    metadata = {}
    for key in QOS_KEYS:
        if key not in specs:
            continue
        value = specs[key]
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value)
        if (isinstance(value, bool) or not isinstance(value, int) or
                not 0 < value <= QOS_VALUE_MAX):
            raise exception.VolumeNotPrepared(_(
                'QoS %(key)s of the volume is %(value)r, not a number of '
                'bytes or operations a second') % {'key': key,
                                                   'value': value})
        metadata[QOS_PREFIX + key] = str(value)
    ignored = sorted(set(specs) - set(QOS_KEYS))
    if ignored:
        LOG.info('QoS specs of a volume not applied in a VM: %s',
                 ', '.join(ignored))
    return metadata


def register(volume_uuid, cinder_volume_id, devpath, read_only, fstype,
             qos=None):
    """Tell the Kata runtime that this volume's bind source is a device.

    Written again on every start, never trusted from before: the device node
    may be a different one since the volume was last connected. ``qos`` is
    what qos_metadata gave, and becomes the limits of the device.
    """
    device = block_device(devpath)
    source = source_path(volume_uuid)
    info = {
        'volume-type': VOLUME_TYPE,
        'device': device,
        'fstype': fstype,
        'options': ['ro' if read_only else 'rw'],
        'metadata': {
            'zun.volume_uuid': volume_uuid,
            'zun.cinder_volume_id': cinder_volume_id or '',
            'zun.device_link': devpath,
            'zun.device_number': _device_number(device),
        },
    }
    info['metadata'].update(qos or {})
    write_registration(source, info)
    LOG.info('Volume %(vol)s goes to its VM as %(dev)s (%(link)s)',
             {'vol': volume_uuid, 'dev': device, 'link': devpath})
    return source


def unregister(volume_uuid):
    remove_registration(source_path(volume_uuid))


def remove_registration(source):
    remove_directory(registration_dir(source))
    try:
        _set_immutable(source, False)
    except OSError:
        pass

    def _complain(_function, path, exc_info):
        if not issubclass(exc_info[0], FileNotFoundError):
            LOG.warning('Could not remove %(path)s under the bind source '
                        '%(source)s: %(e)s',
                        {'path': path, 'source': source,
                         'e': exc_info[1]})

    # With whatever is in it. It should hold nothing, and a source sealed
    # by register does; one from before that may hold what a copy into the
    # container left, and that must not keep the volume connected for good.
    shutil.rmtree(source, onerror=_complain)


def _holders(device):
    """Processes on the node with the device open.

    ⚠️ Needs the host's PID namespace: in a namespace of its own this sees
    no VMM, and every device looks released.
    """
    pids = []
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue
        fd_dir = os.path.join('/proc', pid, 'fd')
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(os.path.join(fd_dir, fd)) == device:
                    pids.append(int(pid))
                    break
            except OSError:
                continue
    return pids


def wait_released(device, timeout):
    """Wait for the VM to close the device; fail if it does not.

    A disconnect under an open device leaves the VMM with a device that
    errors every IO and a reference the kernel cannot drop. A timeout is not
    a release, so it is reported, not assumed.
    """
    deadline = time.monotonic() + timeout
    while True:
        holders = _holders(device)
        if not holders:
            return
        if time.monotonic() >= deadline:
            raise exception.ZunException(_(
                'volume device %(dev)s is still open by %(pids)s; left '
                'connected') % {'dev': device, 'pids': holders})
        time.sleep(1)
