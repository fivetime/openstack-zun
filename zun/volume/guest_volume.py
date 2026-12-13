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
memory is a tmpfs the VM mounts itself.

Each mount -- one volume in one container -- has a registration of its own,
found by the runtime under the bind source of that mount (see
zun.volume.passthrough, and guest_volume.rs in the Kata fork). The volume
is mounted once in the VM and every container binds from there, so one that
mounts it read-only leaves the others able to write.

⚠️ A runtime that does not know these registrations is not told apart from
one that does: it would take the disk for a volume of one container's own.
Only [volume]guest_volume_runtimes says which is which.
"""

import os
import shutil
import tempfile

from oslo_log import log as logging
from oslo_utils import units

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
