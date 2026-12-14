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
    cfg.StrOpt('storage_network',
               help="""
The Neutron network (an ID) over which a capsule's VM mounts its shares.

An nfs volume is otherwise mounted on the node and shared into the VM, at a
cost to the node for every file in it that no limit of the capsule's counts.
With a network named here, a capsule that has nfs volumes, under a runtime in
``guest_volume_runtimes``, gets a second interface on it and its VM mounts
them. The share is granted to the subnet of the capsule's project there
(see ``storage_subnet_pool``).

The network has to lead to the file servers, through ``storage_router``,
without address translation. Its containers do not see the interface, but a
tenant who takes over their VM has it, so put nothing else there, and see
``storage_security_groups``. It belongs to the platform: a tenant that could
put a port on it would reach the file servers too. Name it for zun-api as
well, which then takes a ``subPath`` of an nfs volume.

Not set, the default, keeps the mount on the node.
"""),
    cfg.ListOpt('storage_security_groups',
                default=[],
                help='The security groups (IDs) of a port on '
                     '``storage_network``. One that lets out TCP 2049 to the '
                     'file servers and nothing else either way. Empty gives '
                     'the port none, so that nothing passes.'),
    cfg.StrOpt('storage_subnet_pool',
               help="""
The Neutron subnet pool (an ID) the subnets of projects on
``storage_network`` are carved from.

Each project whose capsules mount shares gets its own, and a share of the
project is granted to it: any capsule of the project may mount any share of
it. A subnet goes back to the pool once its project is deleted and every
grant to it withdrawn. The network has no other subnets: Neutron takes all
of a network's from one pool. The pool must overlap neither the file
servers' subnets nor anything else the router reaches. Tenants' own
networks may overlap it: the VM keeps the storage interface to itself.
"""),
    cfg.IntOpt('storage_subnet_prefixlen',
               default=24,
               min=1,
               max=128,
               help='The prefix length of a project\'s subnet on '
                    '``storage_network``. A project with more capsules '
                    'mounting shares than one holds is given another.'),
    cfg.StrOpt('storage_router',
               help='The Neutron router (an ID) that joins the projects\' '
                    'subnets on ``storage_network`` to the file servers. '
                    'Neutron takes every subnet of a network from one pool, '
                    'so the servers are on another network, which the router '
                    'has an interface on; a project\'s subnet routes to the '
                    'subnets of those interfaces as it is made. The servers '
                    'route back to ``storage_subnet_pool`` through the '
                    'router.'),
    cfg.StrOpt('storage_server_address',
               help='The address the file server is mounted from, when it '
                    'is not the one its exports name. A project\'s subnet on '
                    '``storage_network`` routes to it through '
                    '``storage_router`` too, wherever it is.'),
    cfg.StrOpt('storage_link_cidr',
               help="""
A range of addresses, unused on every node and unrouted, for the links between
a node and the VMs on it that mount NFS exports themselves: two addresses a
VM, so a /20 serves 2048 VMs a node. With it set, such a VM gets a link of
the node's own instead of a port on ``storage_network``: nothing is asked of
Neutron. The node lets a VM reach ``storage_server_address`` at
``storage_server_port`` over it and nothing else, and sends its packets on
from the node's own address. The file server then sees every VM of a node as
that node, so this is refused without ``storage_tls_ca_cert``.
"""),
    cfg.IntOpt('storage_link_mtu',
               default=1500, min=1280,
               help='The MTU of the links of ``storage_link_cidr``: no more '
                    'than that of the node\'s way to the file server.'),
    cfg.IntOpt('storage_server_port',
               min=1, max=65535,
               help='The port the file server is mounted at, when it is not '
                    '2049.'),
    cfg.BoolOpt('storage_tls',
                default=False,
                help="""
VMs that mount NFS exports themselves do so with a client certificate naming
their project (``urn:openstack:project:<id>``, as a URI subject alternative
name) and ``xprtsec=mtls``: the file server is to go by the certificate, not
by the address, and no access is asked of Manila for an address. Instead each
share gets one access rule of type ``cert`` for the project's identity, asked
for with the token of whoever starts a VM that mounts it, and never withdrawn
here. The certificate is asked of Manila by that rule
(``issue_certificate``), again while the VM runs and with this service's own
credentials, which therefore need the role Manila's policy asks for it. No
key of any authority is on the node.
"""),
    cfg.ListOpt('storage_tls_export_hosts',
                default=[],
                help="""
The hosts Manila gives the exports of the file server with that goes by
certificates, as they stand in the export locations. A share whose export
names another host is on a server that does not, and a VM that is to mount it
is refused before any access rule is asked for: the rule would end in error
on the tenant's share. Empty, the default: every share is taken to be on that
server.
"""),
    cfg.StrOpt('storage_tls_ca_cert',
               help="""
For trying things out without an authority: the certificate of one that signs
the client certificates on the node itself, in PEM. With it and
``storage_tls_ca_key`` set, ``storage_tls`` is taken as set and Manila is
asked for neither rule nor certificate: the server must trust this authority
and know the identities by other means.
"""),
    cfg.StrOpt('storage_tls_ca_key',
               help='The private key of ``storage_tls_ca_cert``, in PEM, '
                    'not encrypted. Whoever reads it can name any project to '
                    'the file server: not for a node tenants run on.'),
    cfg.StrOpt('storage_tls_server_ca',
               help='The authority the VMs check the file server\'s '
                    'certificate against, in PEM, when Manila names none '
                    'with the certificates it signs (or, signing on the '
                    'node, when it is not ``storage_tls_ca_cert``). The '
                    'server\'s certificate has to name the address it is '
                    'mounted from.'),
    cfg.IntOpt('storage_tls_cert_days',
               default=90, min=2,
               help='How long a VM\'s client certificate is good for when '
                    'it is signed on the node; otherwise Manila says. A VM '
                    'gets a new one each time it starts, and while it runs '
                    'once fewer than ``storage_tls_renew_days`` are left.'),
    cfg.IntOpt('storage_tls_renew_days',
               default=60, min=1,
               help="""
A running VM is given a new client certificate once the one it has is good
for fewer days than this. Leave room: a VM whose certificate ran out keeps the
connection it has, loses its mounts when that connection is next made anew
(the file server restarting is enough), and does not get them back. Must be
less than the certificates are good for: one that would be due at once is
refused.
"""),
    cfg.IntOpt('storage_tls_renew_interval',
               default=3600,
               help='Seconds between looks at the client certificates of the '
                    'VMs on this node. A negative value disables the look, '
                    'and with it renewal.'),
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
