#    Copyright 2016 IBM Corp.
#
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

from oslo_config import cfg


compute_opts = [
    cfg.BoolOpt(
        'resume_container_state',
        default=False,
        help='restart the containers which are running '
             'before the host reboots.'),
    cfg.BoolOpt(
        'start_containers_the_daemon_left',
        default=False,
        help='When this service starts, start the containers of this host '
             'that dockerd would have started by their restart policies. '
             'For a dockerd run with --restart=false, which starts none: '
             'dockerd starts them the moment it is up, before this service '
             'has removed those the records no longer put on this host, so '
             'one moved to another host while this one was down would run '
             'on both. With it the order is: remove what is not held here, '
             'then start what is. Leave it off where dockerd starts them '
             'itself. A dockerd restarted alone, without live-restore, '
             'starts none either, and they stay stopped until this service '
             'is restarted.'),
    cfg.IntOpt(
        'capsule_grace_period_max',
        default=3600, min=0,
        help='The most seconds the containers of a capsule are given to '
             'stop by themselves. A capsule says how long it needs '
             '(terminationGracePeriodSeconds), or its delete does '
             '(grace_period); more than this is taken for this. While it '
             'waits a capsule holds all it held while it ran, its address '
             'and its claim on the node included, and one thread of this '
             'service outside the pool its other operations share.'),
    cfg.IntOpt(
        'start_containers_the_daemon_left_within',
        default=900, min=0,
        help='Seconds, from when this service starts, in which a container '
             'that start_containers_the_daemon_left starts and that does '
             'not start is tried again. A host that is back is not all '
             'back at once: where this service is up before the network '
             'agent of the host, a port cannot be bound yet and the first '
             'try fails. Tried again after 5, 10, 20 and then every 30 '
             'seconds. After that it is left as the last try left it, with '
             'an error in the log of this service. 0 tries once.'),
    cfg.BoolOpt(
        'remount_container_volume',
        default=True,
        help='remount the volumes of the containers when zun-compute '
             'restarts.'),
    cfg.FloatOpt(
        'reserve_disk_for_image',
        default=0.2,
        help='reserve disk for docker images'),
    cfg.BoolOpt(
        'enable_cpu_pinning',
        default=False,
        help='allow the container with cpu_policy is dedicated'),
    cfg.IntOpt(
        'resource_provider_association_refresh',
        default=300,
        min=0,
        mutable=True,
        # TODO(efried): Provide more/better explanation of what this option is
        # all about. Reference bug(s). Unless we're just going to remove it.
        help="""
Interval for updating zun-compute-side cache of the compute node resource
provider's inventories, aggregates, and traits.
This option specifies the number of seconds between attempts to update a
provider's inventories, aggregates and traits in the local cache of the compute
node.
A value of zero disables cache refresh completely.
The cache can be cleared manually at any time by sending SIGHUP to the compute
process, causing it to be repopulated the next time the data is accessed.
Possible values:
* Any positive integer in seconds, or zero to disable refresh.
"""),
    cfg.BoolOpt(
        'reclaim_unused_images',
        default=True,
        help='Whether to remove images no container on this node is using. '
             'A container gets a quota for what it writes; the image layers '
             'underneath it get none, and nothing ever removes them, so a '
             'node fills up at the pace its tenants pull -- and when it does '
             'it '
             'fails for every tenant on it, including the ones who pulled '
             'nothing. Removing an unused image costs a re-pull if it is '
             'wanted again, which is latency; keeping it costs a node. Only '
             'what the runtime itself reports as unused is considered, so '
             'images belonging to workloads outside Zun on the same runtime '
             'are safe.'),
    cfg.IntOpt(
        'reclaim_unused_images_interval',
        default=3600,
        help='Seconds between sweeps for images nothing is using. Listing '
             'every image and every container on the host is not free, and an '
             'unused image harms nothing for an hour.'),
    cfg.IntOpt(
        'reclaim_unused_images_sweeps',
        default=2, min=1,
        help='How many consecutive sweeps an image must be seen unused before '
             'it is removed. Counted in sweeps rather than in seconds '
             'because the CRI reports no creation time for an image -- there '
             'is no age to compare against -- and because what matters is the '
             'same either way: an image pulled for a container still being '
             'created has not been seen unused twice in a row. The count is '
             'kept in memory, so a restart delays a removal rather than '
             'hastening one.'),
    cfg.IntOpt(
        'image_disk_reserve_percent',
        default=10, min=0, max=100,
        help='How much of the disk images are on is kept free of them, in '
             'percent. A pull that leaves less is stopped, and an image the '
             'node does not have is not pulled while there is less. What an '
             'image unpacks to is not known before it is: a few megabytes '
             'can fill any disk. 0 stops none. Under eventlet a pull of the '
             'CRI driver cannot be stopped.'),
    cfg.IntOpt(
        'image_disk_high_percent',
        default=85, min=0, max=100,
        help='With more than this much of the disk images are on in use, '
             'images no container is using are removed at once, and not '
             'after reclaim_unused_images_sweeps, until '
             'image_disk_low_percent is reached. Has to leave more free '
             'than image_disk_reserve_percent does, or pulls are stopped '
             'before anything is removed. 100 never does. Nothing is '
             'removed without reclaim_unused_images.'),
    cfg.IntOpt(
        'image_disk_low_percent',
        default=80, min=0, max=100,
        help='See image_disk_high_percent.'),
    cfg.IntOpt(
        'image_pull_wait_timeout',
        default=600, min=0,
        help='Seconds a pull waits for another of its project to end, when '
             'the project has as many as [quota] image_pulls allows. The '
             'container fails after that.'),
    cfg.BoolOpt(
        'reclaim_orphan_ports',
        default=True,
        help='Whether to delete Neutron ports whose container no longer '
             'exists. Only ports made for a capsule whose real owner is '
             'outside Zun -- a Kubernetes pod today -- are ever considered; '
             'what a tenant created through the Zun API is theirs, and a port '
             'they meant to keep is indistinguishable from one they forgot. '
             'A port is created with its container and deleted with it, so '
             'these appear only when a delete failed before it got that far, '
             'and then nothing is left that could ever connect the two again: '
             'the container row is hard-deleted. They end at "no address '
             'available" on a subnet, pointing at nothing.'),
    cfg.IntOpt(
        'reclaim_orphan_ports_interval',
        default=900,
        help='Seconds between sweeps for ports whose container is gone. '
             'Nothing is harmed by one outliving its container for a quarter '
             'of an hour, and listing every port on the host is not free.'),
    cfg.IntOpt(
        'reclaim_orphan_ports_grace',
        default=600,
        help='How old a port must be before a missing container is taken as '
             'evidence that it was orphaned. A port made moments ago belongs '
             'to a container being created right now, whose row this node may '
             'simply not have read yet -- deleting it takes the network from '
             'a workload that is starting normally.'),
    cfg.BoolOpt(
        'reclaim_stale_networks',
        default=True,
        help='Whether to sweep this node\'s docker networks (the docker '
             'driver\'s per-node wrapper for a neutron network, made on '
             'demand for the first container here that needs it) and remove '
             'the ones nothing here uses whose neutron network is gone, or '
             'that no other node still wraps. The wrapper is normally removed '
             'when the last container on it leaves this node; a delete that '
             'failed before it got that far, or a neutron network the tenant '
             'removed while the wrapper sat empty, leaves it behind forever, '
             'holding the address pool kuryr made for it.'),
    cfg.IntOpt(
        'reclaim_stale_networks_interval',
        default=900,
        help='Seconds between sweeps of this node\'s docker networks. Each '
             'sweep asks dockerd about every wrapper this node recorded and '
             'neutron whether its network still exists.'),
    cfg.IntOpt(
        'reclaim_node_resources_interval',
        default=600,
        help='Seconds between sweeps that release mounts under the service '
             'volume directory after their volume mapping is gone. Block '
             'devices are not swept because their kernel inventory has no '
             'service ownership marker on a host shared with Nova. A negative '
             'value disables the sweep; zero does not -- oslo reads zero as '
             '"use the default interval".'),
    cfg.IntOpt(
        'reclaim_allocations_interval',
        default=300,
        help='Seconds between sweeps that give back placement allocations '
             'whose container no longer exists on this node. A claim is '
             'written before a container is built and released when it fails, '
             'but a service killed at the wrong moment leaves one behind, and '
             'nothing else ever collects it -- enough of them and the node '
             'reports full while running almost nothing. A negative value '
             'disables the sweep; zero does not -- oslo reads zero as "use '
             'the default interval", so it sweeps more often, not less. The '
             'sweep touches only allocations marked as this service\'s when '
             'host_shared_with_nova is set: nova\'s allocations sit on the '
             'same resource provider.'),
    cfg.StrOpt(
        'identity_file',
        default='$state_path/compute_id',
        help='Where this machine keeps the uuid of its compute node record, '
             'written the first time the service starts with such a record '
             'and compared at every start after. When they differ -- the '
             'host name changed, another machine took it, or the service '
             'was pointed at the database of another cloud -- the service '
             'does not start, because at start it removes from the runtime '
             'what the records do not put on this host, and the wrong '
             'records would have it remove everything. The file must '
             'outlive the service and its container: put it on the host\'s '
             'own disk. Empty to keep no file and compare nothing.'),
    cfg.StrOpt(
        'reclaim_orphan_containers',
        default='all',
        choices=['off', 'docker_only', 'all'],
        help='Whether to reap runtime objects nothing claims any more -- a '
             'task whose container record is gone, which keeps running with '
             'its memory, its VM and its ports, invisible to the daemon that '
             'started it. docker_only sweeps the Docker path, whose '
             'authority (dockerd) is local and complete. all also sweeps the '
             'CRI path, and only the sandboxes that carry this driver\'s '
             'owner label and have no row behind them. That set is one no '
             'other sweep can see: kubezun reconciles capsules that exist '
             'against the pods that own them, and a sandbox whose row is '
             'gone is invisible to it -- the two cannot race for the same '
             'sandbox, because one works on rows and the other on their '
             'absence. On both paths, what the records put on another host '
             'or on none goes as what has no record does. The sweep also '
             'runs once when the service starts, before it restores '
             'anything and before it takes a request, and then without the '
             'minimum age: nothing can be in the making on a host whose '
             'service is not up.'),
    cfg.IntOpt(
        'reclaim_orphan_containers_interval',
        default=600,
        help='Seconds between orphan runtime sweeps.'),
    cfg.IntOpt(
        'reclaim_orphan_containers_min_age',
        default=300,
        help='Seconds a runtime object must have existed before it may be '
             'called an orphan. Below this, a create still in flight and a '
             'leak look exactly alike, and guessing wrong destroys a '
             'container somebody is still waiting for.'),
    cfg.BoolOpt(
        'reclaim_orphan_containers_dry_run',
        default=False,
        help='Log what the sweep would remove and remove nothing. Worth a '
             'cycle or two on a node whose leaks are not yet understood.'),
    cfg.BoolOpt(
        'host_shared_with_nova',
        default=False,
        help='Whether this compute node is shared with nova'),
    cfg.IntOpt(
        'stats_rpc_timeout',
        default=10, min=1,
        help='Seconds the API waits for one compute node to answer a '
             'request for readings or sizes of the containers it runs. '
             'Asked of every node concerned at once; a node that does '
             'not answer in time is listed as failed and the others are '
             'answered as usual.'),
    cfg.IntOpt(
        'show_rpc_timeout',
        default=10, min=1,
        help='Seconds the API waits for a compute node to say what the '
             'runtime says of one container that is asked after. A node '
             'that does not answer in time is taken as one that is not '
             'up, and the container is shown as its record has it. A '
             'node is asked for as long as its service is not counted as '
             'down, which is some minutes after it died: without a time '
             'of its own each look at one of its containers waited the '
             'whole rpc_response_timeout in those, and then failed.'),
    cfg.IntOpt(
        'exec_output_limit',
        default=65536, min=1024, max=2097152,
        help='Bytes of stdout, and as many of stderr, kept from a command '
             'that is run and waited for (execute with run=true). The '
             'command still runs to its end; what it writes beyond this is '
             'read and dropped, and the answer says which streams were '
             'cut (output_truncated, and the X-Zun-Output-Truncated '
             'header). The whole output travels in one RPC reply and is '
             'held by the compute node and the API worker until it is '
             'answered, so this bounds what one request can make them '
             'hold. At most 2 MiB: the reply carries both streams and '
             'their combination, in base64, about 5.4 times this limit, '
             'and has to fit in one message of the RPC broker '
             '(RabbitMQ\'s max_message_size, 16 MiB by default). Exec '
             'output is a channel for a command\'s result, not for files: '
             'copy files with the archive API.'),
    cfg.IntOpt(
        'archive_max_mb',
        default=11,
        min=1,
        max=11,
        help='Largest archive, in MiB, get_archive reads out of a container. '
             'A larger one is refused with 413 as soon as that much has been '
             'read. The archive is held by the compute node and the API '
             'worker and travels in one RPC reply, in base64, which has to '
             'fit in one message of the RPC broker (RabbitMQ\'s '
             'max_message_size, 16 MiB by default) -- hence the most this '
             'may be. More than that is streamed: tar run in the container '
             'with execute and stream=true.'),
]

service_opts = [
    cfg.StrOpt(
        'topic',
        default='zun-compute',
        help='The queue to add compute tasks to.'),
    cfg.IntOpt(
        'thread_pool_size',
        default=64,
        min=1,
        help="""
How many container operations (create, start, stop, delete, image pull
and the like) zun-compute runs at once when it runs on native threads
(OS_ZUN_DISABLE_EVENTLET_PATCHING=true). Each one holds a thread for as
long as it takes, an image pull included; operations beyond this many
wait their turn in the order they arrived. Under eventlet every
operation gets a green thread of its own and this option is not used.
"""),
]

db_opts = [
    cfg.StrOpt(
        'unique_container_name_scope',
        default='',
        choices=['', 'project', 'global'],
        help="""
Sets the scope of the check for unique container names.
The default doesn't check for unique names. If a scope for the name check is
set, a launch of a new container with a duplicate name will result in an
''ContainerAlreadyExists'' error. The uniqueness is case-insensitive.
Setting this option can increase the usability for end users as they don't
have to distinguish among containers with the same name by their IDs.
Possible values:
* '': An empty value means that no uniqueness check is done and duplicate
  names are possible.
* "project": The container name check is done only for containers within the
  same project.
* "global": The container name check is done for all containers regardless of
  the project.
"""),
]

resource_tracker_opts = [
    cfg.IntOpt('reserved_host_disk_mb',
               min=0,
               default=0,
               help="""
Amount of disk resources in MB to make them always available to host. The
disk usage gets reported back to the scheduler from zun-compute running
on the compute nodes. To prevent the disk resources from being considered
as available, this option can be used to reserve disk space for that host.
Possible values:
* Any positive integer representing amount of disk in MB to reserve
  for the host.
"""),
    cfg.IntOpt('reserved_host_memory_mb',
               default=512,
               min=0,
               help="""
Amount of memory in MB to reserve for the host so that it is always available
to host processes. The host resources usage is reported back to the scheduler
continuously from zun-compute running on the compute node. To prevent the host
memory from being considered as available, this option is used to reserve
memory for the host.
Possible values:
* Any positive integer representing amount of memory in MB to reserve
  for the host.
"""),
    cfg.IntOpt('reserved_host_cpus',
               default=0,
               min=0,
               help="""
Number of physical CPUs to reserve for the host. The host resources usage is
reported back to the scheduler continuously from zun-compute running on the
compute node. To prevent the host CPU from being considered as available,
this option is used to reserve random pCPU(s) for the host.
Possible values:
* Any positive integer representing number of physical CPUs to reserve
  for the host.
"""),
]

allocation_ratio_opts = [
    cfg.FloatOpt('cpu_allocation_ratio',
                 default=None,
                 min=0.0,
                 help="""
Virtual CPU to physical CPU allocation ratio.
This option is used to influence the hosts selected by the Placement API. In
addition, the ``AggregateCoreFilter`` will fall back to this configuration
value if no per-aggregate setting is found.
.. note::
   If this option is set to something *other than* ``None`` or ``0.0``, the
   allocation ratio will be overwritten by the value of this option, otherwise,
   the allocation ratio will not change. Once set to a non-default value, it is
   not possible to "unset" the config to get back to the default behavior. If
   you want to reset back to the initial value, explicitly specify it to the
   value of ``initial_cpu_allocation_ratio``.
Possible values:
* Any valid positive integer or float value
Related options:
* ``initial_cpu_allocation_ratio``
"""),
    cfg.FloatOpt('ram_allocation_ratio',
                 default=None,
                 min=0.0,
                 help="""
Virtual RAM to physical RAM allocation ratio.
This option is used to influence the hosts selected by the Placement API. In
addition, the ``AggregateRamFilter`` will fall back to this configuration value
if no per-aggregate setting is found.
.. note::
   If this option is set to something *other than* ``None`` or ``0.0``, the
   allocation ratio will be overwritten by the value of this option, otherwise,
   the allocation ratio will not change. Once set to a non-default value, it is
   not possible to "unset" the config to get back to the default behavior. If
   you want to reset back to the initial value, explicitly specify it to the
   value of ``initial_ram_allocation_ratio``.
Possible values:
* Any valid positive integer or float value
Related options:
* ``initial_ram_allocation_ratio``
"""),
    cfg.FloatOpt('disk_allocation_ratio',
                 default=None,
                 min=0.0,
                 help="""
Virtual disk to physical disk allocation ratio.
This option is used to influence the hosts selected by the Placement API. In
addition, the ``AggregateDiskFilter`` will fall back to this configuration
value if no per-aggregate setting is found.
When configured, a ratio greater than 1.0 will result in over-subscription of
the available physical disk, which can be useful for more efficiently packing
containers created with images that do not use the entire virtual disk.
It can be set to a value between 0.0 and 1.0 in
order to preserve a percentage of the disk for uses other than containers.
.. note::
   If the value is set to ``>1``, we recommend keeping track of the free disk
   space, as the value approaching ``0`` may result in the incorrect
   functioning of instances using it at the moment.
.. note::
   If this option is set to something *other than* ``None`` or ``0.0``, the
   allocation ratio will be overwritten by the value of this option, otherwise,
   the allocation ratio will not change. Once set to a non-default value, it is
   not possible to "unset" the config to get back to the default behavior. If
   you want to reset back to the initial value, explicitly specify it to the
   value of ``initial_disk_allocation_ratio``.
Possible values:
* Any valid positive integer or float value
Related options:
* ``initial_disk_allocation_ratio``
"""),
    cfg.FloatOpt('initial_cpu_allocation_ratio',
                 default=16.0,
                 min=0.0,
                 help="""
Initial virtual CPU to physical CPU allocation ratio.
This is only used when initially creating the ``computes_nodes`` table record
for a given zun-compute service.
Related options:
* ``cpu_allocation_ratio``
"""),
    cfg.FloatOpt('initial_ram_allocation_ratio',
                 default=1.5,
                 min=0.0,
                 help="""
Initial virtual RAM to physical RAM allocation ratio.
This is only used when initially creating the ``computes_nodes`` table record
for a given zun-compute service.
Related options:
* ``ram_allocation_ratio``
"""),
    cfg.FloatOpt('initial_disk_allocation_ratio',
                 default=1.0,
                 min=0.0,
                 help="""
Initial virtual disk to physical disk allocation ratio.
This is only used when initially creating the ``computes_nodes`` table record
for a given zun-compute service.
Related options:
* ``disk_allocation_ratio``
""")
]

opt_group = cfg.OptGroup(
    name='compute', title='Options for the zun-compute service')

ALL_OPTS = (service_opts + db_opts + compute_opts + resource_tracker_opts +
            allocation_ratio_opts)


def register_opts(conf):
    conf.register_group(opt_group)
    conf.register_opts(ALL_OPTS, opt_group)


def list_opts():
    return {opt_group: ALL_OPTS}
