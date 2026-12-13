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

from oslo_config import cfg


volume_group = cfg.OptGroup(name='volume',
                            title='Options for the container volume')

volume_opts = [
    cfg.StrOpt('driver',
               default='cinder',
               deprecated_for_removal=True,
               help='Defines which driver to use for container volume.'),
    cfg.ListOpt('driver_list',
                default=['cinder', 'local', 'emptydir', 'nfs'],
                help="""Defines the list of volume driver to use.
Possible values:
* ``cinder``
* ``local``
* ``emptydir``
* ``nfs``
Services which consume this:
* ``zun-compute``
Interdependencies to other options:
* None
"""),
    cfg.IntOpt('max_contents_size',
               default=1048576,
               min=1,
               help='The largest file, in bytes, a container may be handed '
                    'as contents (a bind mount written on the node). The '
                    'file is written to the node\'s own disk, which every '
                    'container on the node shares.'),
    cfg.StrOpt('volume_dir',
               default='$state_path/mnt',
               help='At which the docker volume will create.'),
    cfg.StrOpt('fstype',
               default='ext4',
               help='Default filesystem type for volume.'),
    cfg.ListOpt('block_passthrough_runtimes',
                default=[],
                help="""
Runtimes whose containers are given their Cinder volumes as block devices.

A container under one of these runtimes never sees its Cinder volume
mounted on the node. The node connects the volume and leaves it a raw
device; the VM the runtime starts for the container plugs it in and its own
kernel mounts the filesystem. So the node's kernel never reads a filesystem
a tenant could have written, and the IO does not pass through a shared
filesystem on its way.

Only a Kata Containers runtime can do this (its direct volumes, which the
runtime finds under ``kata_direct_volumes_dir``). A runtime not listed here
keeps the node mount and bind mount. Empty, the default, keeps every
runtime on the node mount.
"""),
    cfg.ListOpt('guest_volume_runtimes',
                default=[],
                help="""
Runtimes whose capsules keep their scratch directories inside the VM.

An emptyDir is otherwise a directory on the node, shared into the VM of the
capsule. Sharing costs the node a file descriptor and some kernel memory for
every file in it, which no limit of the capsule's accounts for. Under a
runtime listed here an emptyDir is an image file of a fixed size, plugged
into the VM as a disk; one with medium ``Memory`` is a tmpfs of the VM's.
A Cinder volume is connected by the node and plugged into the VM, which
mounts it; the node never does.
A mount of only a directory inside such a volume (``subPath``) needs this
too.

The runtime has to know direct volumes that the containers of a pod share
(``sharedInPod``), which the Kata Containers of this fork does. Empty, the
default, keeps every runtime on the shared directory. A capsule created
before its runtime was listed keeps the directory it has.
"""),
    cfg.StrOpt('empty_dir_image_dir',
               help='Where the disks of emptyDir volumes are made that go '
                    'into a VM. They grow with what tenants write: name a '
                    'directory on a filesystem the node can live without. '
                    'volume_dir when not set.'),
    cfg.IntOpt('empty_dir_size',
               default=10,
               min=1,
               help='The size in GiB of an emptyDir that names no sizeLimit, '
                    'under a runtime in ``guest_volume_runtimes``. Disk is '
                    'used as files are written, not when it is made.'),
    cfg.IntOpt('empty_dir_max_size',
               default=100,
               min=1,
               help='The largest emptyDir in GiB under a runtime in '
                    '``guest_volume_runtimes``. The API refuses a larger '
                    'sizeLimit where its configuration names those runtimes '
                    'too; a node that gets one anyway makes this size.'),
    cfg.StrOpt('kata_direct_volumes_dir',
               default='/run/kata-containers/shared/direct-volumes',
               help='Where the Kata runtime looks up a direct volume by its '
                    'mount source. Must be the path the runtime uses on the '
                    'node.'),
    cfg.StrOpt('kata_sandboxes_dir',
               default='/run/kata',
               help='Where the Kata runtime keeps the management socket of '
                    'each sandbox. It is asked there to grow a volume inside '
                    'the VM.'),
    cfg.StrOpt('block_passthrough_source_dir',
               default='/run/zun/block-volumes',
               help="""
Where the mount sources of passed-through volumes are made.

A source here is an empty directory the container runtime never shares: it
only names the volume to the Kata runtime. It must be on a filesystem the
node empties when it boots (tmpfs, as /run is), and dockerd must see it at
the same path. After a reboot the source is gone until Zun connects the
volume again, and dockerd refuses a container whose bind source is missing
-- rather than starting it with an empty shared directory where the volume
should be.
"""),
    cfg.IntOpt('block_passthrough_release_timeout',
               default=30,
               min=0,
               help='Seconds to wait, after a container is gone, for its VM '
                    'to close a passed-through volume before the node '
                    'disconnects it. A volume still open after that is left '
                    'connected and the detach fails.'),
    cfg.BoolOpt('use_multipath',
                default=False,
                help="""
Use multipath connection of volume

Volumes can be connected as multipath devices. This will provide high
availability and fault tolerance.
"""),
    cfg.BoolOpt(
        'host_dedicated_to_capsules',
        default=False,
        help='Whether this compute node runs capsules and nothing else. '
             'Shared filesystems are mounted on the node and the file server '
             'authorises the node, so every tenant share mounted here is '
             'readable by anything holding this node\'s identity. On a node '
             'that serves only capsules that is the platform itself; on a '
             'node shared with a kubelet or with nova it is also whatever '
             'else runs there with host networking, which is a different '
             'tenant\'s workload. Left false, this node refuses to mount a '
             'shared filesystem at all -- the refusal is visible, whereas the '
             'exposure is not. Set it only where the operator can say the '
             'node carries no other tenant\'s workload.'),
    cfg.IntOpt('timeout_wait_volume_available',
               default=60,
               help='Defines the timeout on waiting volume to become '
                    'available after its creation.'),
    cfg.IntOpt('timeout_wait_volume_deleted',
               default=60,
               help='Defines the timeout on waiting volume to be deleted.'),
]


ALL_OPTS = (volume_opts)


def register_opts(conf):
    conf.register_group(volume_group)
    conf.register_opts(ALL_OPTS, group=volume_group)


def list_opts():
    return {volume_group: ALL_OPTS}
