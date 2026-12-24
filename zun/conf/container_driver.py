# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from oslo_config import cfg

driver_opts = [
    cfg.StrOpt('container_driver',
               default='docker',
               help="""Defines which driver to use for controlling container.
Possible values:

* ``docker``
* ``cri`` (containers and capsules over the CRI runtime, no docker daemon
  required. `docker cp` -- get_archive/put_archive -- is the one thing it
  does not serve yet, so a fleet mixing this with ``docker`` answers that
  one command differently depending on where a container landed.)

Services which consume this:

* ``zun-compute``

Interdependencies to other options:

* None
"""),
    cfg.StrOpt('capsule_driver',
               default='cri',
               help="""Defines which driver to use for controlling capsule.
Possible values:

* ``docker``
* ``cri``

Services which consume this:

* ``zun-compute``

Interdependencies to other options:

* None
"""),
    cfg.IntOpt('default_sleep_time', default=1,
               help='Time to sleep (in seconds) during waiting for an event.'),
    cfg.IntOpt('default_timeout', default=60 * 10,
               help='Maximum time (in seconds) to wait for an event.'),
    cfg.StrOpt('floating_cpu_set',
               default="",
               help='Define the cpusets to be excluded from pinning'),
    cfg.StrOpt('container_runtime', default='runc',
               help='Define the runtime to create container with. '
                    'Default value in Zun is ``runc``.'),
    cfg.ListOpt('docker_resolver_runtimes',
                default=['runc', 'crun', 'io.containerd.runc.v2'],
                help='Runtimes whose containers can reach the resolver docker '
                     'puts at 127.0.0.11 on a user-defined network. It '
                     'listens in the container\'s network namespace, which a '
                     'process run by runc shares. A process in a VM (kata-*) '
                     'or behind gVisor\'s own network stack (runsc) does not: '
                     'its 127.0.0.11 has nothing behind it and every lookup '
                     'fails. A container whose runtime is not listed, and '
                     'which asked for no resolver of its own, is given the '
                     'dns_nameservers of its networks\' subnets instead, as '
                     'a capsule is.'),
    cfg.IntOpt('default_memory_swap',
               default=-1,
               help='The default memory swap size in MB (default is -1 '
                    'which enable unlimited swap).'),
    cfg.IntOpt('minimum_memory',
               default=4,
               help='The minimum memory size in MB allowed to set '
                    'when run/create container.'),
    cfg.IntOpt('maximum_memory',
               default=8192,
               help='The maximum memory size in MB allowed to set '
                    'when run/create container.'),
    cfg.FloatOpt('minimum_cpus',
                 default=0.1,
                 help='The minimum number of virtual cpus allowed to set '
                 'when run/create container.'),
    cfg.FloatOpt('maximum_cpus',
                 default=16.0,
                 help='The maximum number of virtual cpus allowed to set '
                 'when run/create container.'),
    cfg.IntOpt('minimum_disk',
               default=1,
               help='The minimum disk size in GB that user can set '
                    'when run/create container.'),
    cfg.IntOpt('maximum_disk',
               default=160,
               help='The maximum disk size in GB that user can set '
                    'when run/create container.'),
    cfg.StrOpt('probe_helper_path',
               default='/opt/kubezun/probe',
               help='Directory on this host holding the probe helper, mounted '
                    'read-only into any container that declares a probe. A '
                    'probe must run inside the container -- nothing outside '
                    'can reach it -- and a distroless image has no shell, curl '
                    'or wget to run, so without this a container that is '
                    'answering perfectly well reports as unhealthy. Empty '
                    'disables the mount.'),
    cfg.StrOpt('probe_helper_mount',
               default='/.kubezun',
               help='Where the probe helper appears inside the container. '
                    'Chosen to be somewhere no image is likely to use; the '
                    'rewritten probe command has to agree with it.'),
    cfg.ListOpt('allowed_capabilities',
                default=['NET_BIND_SERVICE'],
                help='Linux capabilities a capsule container may ADD through '
                     'its securityContext. Anything outside this list is '
                     'refused rather than silently dropped. The default is the '
                     'one capability Kubernetes PodSecurity "restricted" itself '
                     'allows -- binding a privileged port -- because a tenant '
                     'that can add arbitrary capabilities (SYS_ADMIN, '
                     'NET_ADMIN, ...) has, inside its Kata guest, most of what '
                     '"privileged" would have granted, which this platform '
                     'refuses outright. Dropping capabilities is never '
                     'restricted. Widen this only for a trusted tenant on a '
                     'dedicated compute host.'),
    cfg.IntOpt('default_memory',
               default=512,
               help='The default memory in MB a container can use '
                    '(will be used if user do not specify '
                    'container\'s memory). This value should be '
                    'in range [minimum_memory, maximum_memory].'),
    cfg.FloatOpt('default_cpu',
                 default=1.0,
                 help='The default number of cpus a container can use '
                 '(will be used if user do not specify '
                 'a container\'s cpus). This value should be '
                 'in range [minimum_cpus, maximum_cpus]'),
    cfg.IntOpt('cri_exec_timeout',
               default=30,
               help='Seconds a command run through the capsule exec endpoint '
                    'may take before the runtime kills it. Keep it below '
                    '[DEFAULT] rpc_response_timeout: a command that outlives '
                    'that never sends a reply, so the caller sees a server '
                    'error instead of the timeout that actually happened.'),
    cfg.IntOpt('cri_read_timeout',
               default=15,
               help='Seconds a CRI call that only reads -- a status, a list, '
                    'a statistics sample -- may take. Every call to the '
                    'runtime is bounded: a call about a sandbox whose shim '
                    'has stopped answering does not return at all, and on '
                    'this service each one keeps a worker thread with it, '
                    'so twenty of them are enough to stop every call to the '
                    'runtime on the node. Short, because reads come often: '
                    'a node is scraped for statistics every few seconds.'),
    cfg.IntOpt('cri_request_timeout',
               default=120,
               help='Seconds a CRI call that changes something -- creating, '
                    'starting, stopping or removing a sandbox or a '
                    'container -- may take. The same bound, and the same '
                    'default, as the kubelet\'s --runtime-request-timeout. '
                    'A stop is allowed its grace period on top.'),
    cfg.IntOpt('cri_stop_timeout',
               min=1,
               help="""
Seconds the stop of a sandbox, or of one of its containers, may take; unset is
``cri_request_timeout``. A stop is allowed its grace period on top.

When the stop does not end in time, the VM of a sandbox is killed so that it
goes at all. A VM runtime may need long to stop for a good reason: it unmounts
the volumes it was handed as block devices, and an unmount writes back what the
guest has not written yet -- on a volume whose writes are throttled, minutes'
worth. Killed before that ends, the guest loses it. Set this above the longest
the runtime waits for that (ten minutes for the Kata Containers fork that
waits for it).
"""),
    cfg.IntOpt('cri_pull_timeout',
               default=1800,
               help='Seconds an image pull may take. Far longer than any '
                    'other call, because a pull is bounded by the image and '
                    'the registry rather than by the runtime, but still '
                    'bounded: a pull that will never finish must not keep '
                    'its worker thread forever.'),
    cfg.IntOpt('cri_push_timeout',
               default=600,
               help='Seconds a push of a committed image to its registry '
                    'may take. It carries whatever the container wrote, so '
                    'it is bounded by the tenant rather than by anything '
                    'this node decides.'),
    cfg.BoolOpt('cri_registry_insecure',
                default=False,
                help='Reach the registry over plain HTTP when pushing a '
                     'committed image. For a development registry only: it '
                     'puts the credential on the wire in the clear.'),
    cfg.StrOpt('cri_registry_hosts_dir',
               default='',
               help='The directory of per-registry settings on the node, '
                    'in containerd\'s certs.d layout, for pushing a '
                    'committed image: the one the runtime\'s own pulls '
                    'are configured with (config_path). It is where a '
                    'registry\'s own certificate authority is named. '
                    'Read by containerd, so a path on the node. Empty '
                    'pushes with the system\'s authorities only.'),
    cfg.IntOpt('cri_archive_timeout',
               default=120,
               help='Seconds a `docker cp` into or out of a container may '
                    'take. Longer than an ordinary exec because it moves '
                    'a file rather than answering a question, and the '
                    'archive travels through the runtime rather than past '
                    'it.'),
    cfg.StrOpt('cri_containerd_address',
               default='unix:///run/containerd/containerd.sock',
               help='Where containerd listens. The CRI is served here and '
                    'so are the services behind it that a commit needs, so '
                    'one address covers both.'),
    cfg.StrOpt('cri_root_dir',
               default='/var/lib/containerd',
               help="The runtime's own root, whose disk a block IO limit "
                    'names. A throttle rule has to name a device, and the '
                    'device is the one a container writes to -- so this has '
                    'to be where the runtime keeps container filesystems, '
                    'not where zun keeps its own files.'),
    cfg.StrOpt('cri_snapshotter',
               default='',
               help='Name of the containerd snapshotter the CRI prepares '
                    'this node\'s containers with. Restarting an exited '
                    'container carries its writable layer into the '
                    'replacement by asking this snapshotter where the layer '
                    'lives, so a name that does not match the node makes a '
                    'restart fall back to a fresh container from the image. '
                    'Left empty -- the default -- the runtime is asked '
                    'instead, which cannot drift the way a second copy of '
                    'the setting can; set it only to override what the '
                    'runtime reports.'),
    cfg.StrOpt('cri_nri_state_file',
               default='/run/zun-nri/state',
               help='The file the zun-nri plugin (contrib/zun-nri) holds a '
                    'lock on while it is registered with the runtime. The '
                    'runtime interface has no field for --pids-limit, '
                    '--shm-size, --ulimit, --tmpfs or --init; the plugin '
                    'puts them into the container\'s specification. A '
                    'container asking for one of them is refused on a node '
                    'where nothing holds this file, rather than started '
                    'without it. The compute service has to see the same '
                    'file the plugin writes.'),
    cfg.ListOpt('runtimes_dropping_pids_limit',
                default=[],
                help='Runtimes that are given a limit on the number of '
                     'processes and do not keep it. A container asking for '
                     '--pids-limit under one of them is refused, by either '
                     'driver, rather than started unbounded. Kata '
                     'Containers before the release that carries the limit '
                     'into the guest belongs here (kata-qemu and the like): '
                     'its shim removes the limit from the specification.'),
    cfg.ListOpt('runtimes_dropping_shm_size',
                default=[],
                help='Runtimes that give a container a /dev/shm of their '
                     'own size whatever was asked for. A container asking '
                     'for --shm-size under one of them is refused, by '
                     'either driver. Kata Containers before the release '
                     'that honours the size belongs here: its /dev/shm is '
                     '64M in every container.'),
    cfg.StrOpt('cri_log_root',
               default='/var/log/zun/capsules',
               help='Directory the runtime writes capsule container logs to. '
                    'A container\'s files are removed with it, and rotated '
                    'while it runs by cri_log_max_size.'),
    cfg.IntOpt('cri_log_max_size',
               default=10,
               min=0,
               help='MiB a capsule container\'s log may reach before it is '
                    'moved aside and a new file started; 0 never rotates. '
                    'What a container may keep is this times '
                    'cri_log_max_files, and every file kept is read back for '
                    'a logs request, so raising either makes each such '
                    'request larger. A container can write past it for up to '
                    'cri_log_rotate_interval.'),
    cfg.IntOpt('cri_log_max_files',
               default=2,
               min=2,
               help='Log files kept per capsule container, counting the one '
                    'being written. Not below 2: the runtime is still writing '
                    'to the old file until it has reopened the new one.'),
    cfg.IntOpt('cri_log_budget',
               default=0,
               min=0,
               help='MiB that everything under cri_log_root may come to on '
                    'this node; 0, the default, sets no size. Past it, what '
                    'capsules that have finished and given back all they '
                    'held have printed is removed, the one that finished '
                    'longest ago first, until the rest fits: a capsule that '
                    'holds nothing of the node is limited by nothing of the '
                    'node, and each keeps cri_log_max_size times '
                    'cri_log_max_files for every container until it is '
                    'deleted. The logs of such a capsule are then answered '
                    'as gone (410). What running capsules, and those that '
                    'will run again, have printed is counted and never '
                    'removed, so this is not a limit on them.'),
    cfg.IntOpt('cri_log_rotate_interval',
               default=10,
               min=1,
               help='Seconds between looks at the size of capsule container '
                    'logs. A look that finds nothing costs one directory '
                    'listing.'),
    cfg.StrOpt('cri_hosts_root',
               default='/var/lib/zun/capsule-hosts',
               help='Directory of the /etc/hosts file each capsule\'s '
                    'containers are given, removed with the capsule. It has '
                    'to be the same path for this service and the runtime.'),
    cfg.StrOpt('cri_sandbox_cgroup_parent',
               default='zun.slice',
               help='Cgroup slice each capsule sandbox is placed under, one '
                    'child per capsule. Naming it is not optional bookkeeping: '
                    'the runtime reports a sandbox no cgroup as having no '
                    'accounting at all, and the stats call that carries the '
                    'network counters fails outright rather than returning '
                    'what it can. On a kata capsule the figures under here '
                    'describe the virtual machine, which is the right unit '
                    'for a node and the wrong one for a container.'),
    cfg.StrOpt('cri_cgroup_driver',
               default='auto',
               choices=['auto', 'cgroupfs', 'systemd'],
               help='How a capsule sandbox\'s cgroups are named and limited. '
                    'A runtime whose runc is told SystemdCgroup=true -- which '
                    'is what a node that is also a Kubernetes node with the '
                    'systemd cgroup driver has -- refuses a cgroup path and '
                    'takes only a systemd slice, and systemd resets whatever '
                    'is written into a slice\'s files by hand. "auto" reads '
                    'each runtime\'s SystemdCgroup from containerd\'s own '
                    'config; the other two say it for every runtime.'),
    cfg.ListOpt('cri_pod_cgroup_runtimes',
                default=['runc', 'runsc'],
                help='Runtimes for which the driver writes the pod-level '
                     'cgroup ceilings (cpu.max, memory.max) before creating '
                     'the sandbox -- the job kubelet does in a Kubernetes '
                     'node, which nothing else does here. It is the only '
                     'place a limit can bite for a runtime whose every '
                     'process lives in the pod cgroup: gVisor holds all '
                     'containers inside one sandbox process, so the '
                     'per-container cgroups hold nothing. A VM runtime '
                     '(kata-*) does not belong on this list: it enforces '
                     'inside the guest, and capping the VMM at the members\' '
                     'sum would starve the VMM itself.'),
    cfg.IntOpt('default_disk',
               default=10,
               help='The default disk size a container can use '
                    '(will be used if user do not specify '
                    'container\'s disk). This value should be '
                    'in range [minimum_disk, maximum_disk]. Default '
                    'is 10 (GiB).'),
    cfg.BoolOpt('disk_holds_image',
                default=False,
                help='Whether the disk of a container holds its image as '
                     'well as what the container writes, as the root disk '
                     'of a server holds its image. Off, the default, a '
                     'container may write all of its disk whatever its '
                     'image comes to. On, it may write what its image '
                     'leaves, and an image that is not smaller than the '
                     'disk is refused before it is pulled, with the size to '
                     'ask for; the quota for disk and what the scheduler '
                     'allocates of a node then cover images. An image is '
                     'counted as its layers are sent (compressed, the size '
                     'a registry shows), not as they come to unpacked on '
                     'the node: its owner can read the first before asking '
                     'and nobody the second. Only for images pulled through '
                     '[image_cache], where that size is known before the '
                     'pull; any other image is counted as nothing. '
                     'Containers that exist are not changed. A member of a '
                     'capsule is held to it like a container.')
]


ALL_OPTS = (driver_opts)


def register_opts(conf):
    conf.register_opts(ALL_OPTS)


def list_opts():
    return {"DEFAULT": ALL_OPTS}
