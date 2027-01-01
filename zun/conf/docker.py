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

docker_group = cfg.OptGroup(name='docker',
                            title='Options for docker')

docker_opts = [
    cfg.FloatOpt('show_wait',
                 default=0, min=0,
                 help='Seconds a show of a container gives the runtime '
                      'before it says what the record holds instead. '
                      'dockerd holds a container\'s lock for the whole of '
                      'its start and an inspect asks for the same lock, so '
                      'where a start boots a VM and makes a port, every show '
                      'of a container being started, or restarted under its '
                      'policy, waits those seconds out. Zero, the default, '
                      'waits for the runtime however long it takes.'),
    cfg.IntOpt('show_recent',
               default=30, min=1,
               help='Seconds since the runtime last answered for a container '
                    'within which ``show_wait`` applies to it. Past that a '
                    'show waits for the runtime as it does without '
                    '``show_wait``, so that a runtime that has stopped '
                    'answering is not shown as it was for longer than this.'),
    cfg.BoolOpt('watch_events',
                default=True,
                help='Listen to the runtime for containers that end, are '
                     'restarted under their policy or change health by '
                     'themselves, and bring the record of each up to date '
                     'as it happens. Without it such a change is found by '
                     'the state sync, up to sync_container_state_interval '
                     'later, and a restart that began and ended between '
                     'two syncs is not seen as one.'),
    cfg.BoolOpt('verify_wiring',
                default=True,
                help='After starting a container, check that the host-side '
                     'interface kuryr makes for each of its neutron ports '
                     'actually exists, and refuse the start when it does '
                     'not. Every status said the container was fine while '
                     'its packets went nowhere: docker said running, the '
                     'port said ACTIVE -- the one witness that does not '
                     'lie is the interface in the host network namespace. '
                     'Assumes zun-compute shares the host network '
                     'namespace, as the charts deploy it; turn it off '
                     'where it does not.'),
    cfg.IntOpt('verify_wiring_timeout',
               default=10, min=1,
               help='Seconds to wait for the host-side interface to appear '
                    'after a start before calling the container unwired. '
                    'Plumbing is ordinarily complete when docker start '
                    'returns; this covers a slow node, not a broken one.'),
    cfg.StrOpt('docker_remote_api_version',
               default='1.40',
               help='Docker remote API version. Override it according to '
                    'specific docker API version in your environment.'),
    cfg.IntOpt('sample_deadline',
               default=5, min=1,
               help='Seconds a node spends reading the counters of its '
                    'containers for one request. They are read together; '
                    'one the runtime has not answered about by then goes '
                    'without a reading this time and the others are '
                    'answered. Keep it below [compute] stats_rpc_timeout, '
                    'or the whole node is listed as failed instead.'),
    cfg.IntOpt('default_timeout',
               default=45,
               help='Seconds a call to the container runtime may take '
                    'before the client gives up. Keep it below [DEFAULT] '
                    'rpc_response_timeout: at sixty, the same as that one, '
                    'the two expire together and the RPC always loses -- so '
                    'every slow runtime call reached the caller as "the node '
                    'stopped answering" rather than as what actually went '
                    'wrong. Seen with `docker update --cpus` on a VM '
                    'runtime, where the runtime hangs and the real error was '
                    'never delivered.'),
    cfg.IntOpt('start_timeout',
               default=180,
               help='Seconds a start, and the start in a restart, may take '
                    'before it is recorded as failed; never less than '
                    'default_timeout. Nobody waits for these on a call, so '
                    'rpc_response_timeout does not bound them. Containers '
                    'started together on a node are given their networks '
                    'one after another, two or three seconds each: past '
                    'the wait the last of them were recorded as not '
                    'started, and the runtime started them all the same.'),
    cfg.StrOpt('api_url',
               default='unix:///var/run/docker.sock',
               help='API endpoint of docker daemon'),
    cfg.StrOpt('docker_remote_api_url',
               default='tcp://$docker_remote_api_host:$docker_remote_api_port',
               help='Remote API endpoint of docker daemon'),
    cfg.BoolOpt('api_insecure',
                default=False,
                help='If set, ignore any SSL validation issues'),
    cfg.StrOpt('ca_file',
               help='Location of CA certificates file for '
                    'securing docker API requests (tlscacert).'),
    cfg.StrOpt('cert_file',
               help='Location of TLS certificate file for '
                    'securing docker API requests (tlscert).'),
    cfg.StrOpt('key_file',
               help='Location of TLS private key file for '
                    'securing docker API requests (tlskey).'),
    cfg.StrOpt('docker_remote_api_host',
               default='$my_ip',
               help='Defines the remote API host for the docker daemon.'),
    cfg.StrOpt('docker_remote_api_port',
               default='2375',
               help='Defines the remote API port for the docker daemon.'),
    cfg.IntOpt('execute_timeout',
               default=30,
               help='Seconds a command run through the exec endpoint may take '
                    'before it is killed. The same limit the CRI driver keeps '
                    'as [container_driver] cri_exec_timeout, because the two '
                    'answer the same request and a caller cannot tell which '
                    'driver is behind it. Keep it below [DEFAULT] '
                    'rpc_response_timeout: a command that outlives that never '
                    'sends a reply, so the caller sees a server error instead '
                    'of the timeout that actually happened. Five, the old '
                    'default, is short enough that ordinary commands hit it -- '
                    'anything that waits on the network usually does.'),
    cfg.StrOpt('docker_data_root',
               default='/var/lib/docker',
               deprecated_for_removal=True,
               help='Root directory of persistent Docker state.'),
    cfg.IntOpt('default_swap',
               default=0,
               help='Swap in MB granted to a container that does not ask '
                    'for any. Zero, because most workloads want none and a '
                    'runtime default of twice the memory limit is a great '
                    'deal of swap to hand out by accident. -1 allows swap '
                    'without limit.'),
    cfg.IntOpt('default_pids_limit',
               default=-1,
               help='PidsLimit applied to containers that do not carry a '
                    'pids_limit of their own. A fork bomb in a runc '
                    'container exhausts the host PID table and scheduler '
                    'with it, so a node serving untrusted tenants should '
                    'set this. -1 leaves the runtime default (unlimited).'),
    cfg.ListOpt('default_ulimits',
                item_type=cfg.types.String(
                    regex=r'^[a-z]+=(-1|\d+)(:(-1|\d+))?$'),
                default=[],
                help='Resource limits applied to containers that do not set '
                     'the one of that name themselves, each written as '
                     'docker writes it: name=soft[:hard], for example '
                     'nofile=1048576:1048576. Empty leaves the default of '
                     'the runtime. The guest agent of Kata Containers hands '
                     'a container its own nofile limit of 1073741824, and a '
                     'program that closes every descriptor up to its limit '
                     'when it starts takes ten seconds over that.'),
    cfg.BoolOpt('cpu_hard_limit',
                default=True,
                help='Hold a container to the CPUs it asked for. The cpu of '
                     'a container is sent as CPU shares, a weight that only '
                     'bites when the host is contended, and with this set '
                     'also as a CFS quota over a 100ms period, so a '
                     'container never uses more than it asked for, and a '
                     'VM-based runtime such as Kata sizes the guest from it. '
                     'Unset it to send shares alone and let containers use '
                     'spare CPU beyond their share, as releases before this '
                     'option did.'),
    cfg.StrOpt('containerd_address',
               help='Where the containerd that dockerd runs its containers '
                    'on listens. Used for one call only: ending a container '
                    'that holds a passed-through block volume, which '
                    'dockerd cannot do without risking the data on it (see '
                    'passthrough_release_timeout). Unset, [DEFAULT] '
                    'cri_containerd_address is used: the same containerd '
                    'when dockerd is started with --containerd pointing '
                    'there.'),
    cfg.StrOpt('containerd_namespace',
               default='moby',
               help='The containerd namespace dockerd keeps its containers '
                    'in (dockerd --containerd-namespace).'),
    cfg.IntOpt('passthrough_release_timeout',
               default=660,
               min=0,
               help='Seconds to wait, after a container holding a '
                    'passed-through block volume was told to end, for it '
                    'to be gone. A VM runtime reports such a container '
                    'ended only once the guest has written its volume back '
                    'and let go of it, which on a slow or throttled volume '
                    'takes minutes; anything that ends the VM before then '
                    '-- dockerd kills the VM ten seconds after a SIGKILL '
                    'that did not end the container -- loses what the '
                    'guest had not written. So these containers are never '
                    'killed through dockerd: they are signalled through '
                    'it, and killed through containerd, and waited for. '
                    'Keep this above the runtime\'s own bound on that wait '
                    '(600 seconds in the Kata shim that waits for it). '
                    'Past it, the container is killed through dockerd.'),
    cfg.StrOpt('default_registry',
               help='The default registry from which docker images are '
                    'pulled. Its value can be the registry domain name '
                    '(e.g. docker.io) or None.'),
    cfg.StrOpt('default_registry_username',
               help='The username of the default registry.'),
    cfg.StrOpt('default_registry_password',
               help='The password of the default registry.'),
]

ALL_OPTS = (docker_opts)


def register_opts(conf):
    conf.register_group(docker_group)
    conf.register_opts(ALL_OPTS, docker_group)


def list_opts():
    return {docker_group: ALL_OPTS}
