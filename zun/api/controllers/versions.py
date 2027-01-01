# All Rights Reserved.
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


from webob import exc

from zun.common.i18n import _

# NOTE(yuntong): v1.0 is reserved to indicate Ocata's API, but is not presently
#             supported by the API service. All changes between Ocata and the
#             point where we added microversioning are considered backwards-
#             compatible, but are not specifically discoverable at this time.
#
#             The v1.1 version indicates this "initial" version as being
#             different from Ocata (v1.0), and includes the following changes:
#
#             Add details of new api versions here:

#
# For each newly added microversion change, update the API version history
# string below with a one or two line description. Also update
# rest_api_version_history.rst for extra information on microversion.
REST_API_VERSION_HISTORY = """REST API Version History:

    * 1.1 - Initial version
    * 1.2 - Support user specify pre created networks
    * 1.3 - Add auto_remove to container
    * 1.4 - Support list all container host and show a container host
    * 1.5 - Add runtime to container
    * 1.6 - Support detach network from a container
    * 1.7 - Disallow non-admin users to force delete containers
    * 1.8 - Support attach a network to a container
    * 1.9 - Add support set container's hostname
    * 1.10 - Make delete container async
    * 1.11 - Add mounts to container create
    * 1.12 - Add support to stop container before delete
    * 1.13 - Add support for listing networks of a container
    * 1.14 - Add support to rename the container from update api
    * 1.15 - Remove add_security_group and remove_security_group
    * 1.16 - Modify restart_policy to capsule spec content
    * 1.17 - Add support for detaching ports
    * 1.18 - Modify the response of network list
    * 1.19 - Introduce container resize API
    * 1.20 - Convert type of 'command' from string to list
    * 1.21 - Add support privileged
    * 1.22 - Add healthcheck to container create
    * 1.23 - Add attribute 'type' to parameter 'mounts'
    * 1.24 - Add exposed_ports to container
    * 1.25 - Encode/Decode archive file
    * 1.26 - Introduce Quota support
    * 1.27 - Add support for deleting networks
    * 1.28 - Add support cpuset
    * 1.29 - Add enable_cpu_pinning to compute_node
    * 1.30 - Introduce API resource for representing private registry
    * 1.31 - Add 'registry_id' to containers
    * 1.32 - Make capsule deletion asynchronized
    * 1.33 - Add 'finish_time' to container actions
    * 1.34 - Add 'init_containers' to capsule
    * 1.35 - Support exposing container ports in capsule
    * 1.36 - Add 'tty' to container
    * 1.37 - Add 'tty' and 'stdin' to capsule
    * 1.38 - Add 'annotations' to capsule
    * 1.39 - Support requested host on container creation
    * 1.40 - Add support for specifying entrypoint of the image
    * 1.41 - Add exit_code to the container -- what its process returned
    * 1.42 - Filter the container list by label
    * 1.43 - Follow a container's logs instead of reading them once
    * 1.44 - Add started_at to the container -- when its current run began
    * 1.45 - Let a capsule template name its runtime, availability zone,
             architecture and security groups
    * 1.46 - Report a capsule's network counters beside its container stats
    * 1.47 - Add size_rw and size_measured_at to the container: what it has
             written over its image, as last reported by its host
    * 1.48 - Add ?raw=true to container stats: the counters themselves,
             before anything is computed from them
    * 1.49 - Add health to the container: the runtime's verdict on its
             healthcheck (starting, healthy, unhealthy), which a caller
             waiting for a dependency to be ready has to be able to read
    * 1.50 - Add user to the container: which user its process runs as.
             Without it a container that asked to drop to an unprivileged
             user ran as root, and nothing said so
    * 1.51 - Add exposed_ports to the container response: the ports it
             declares it listens on. A declaration, as docker's --expose
             is; it opens nothing.
    * 1.52 - Add read_only to a mount: the attachment is bound read-only.
             Without it a file handed in as a secret could be rewritten
             by the container, and grown until the node's disk was full.
    * 1.53 - Add create-time options docker has: extra_hosts, dns_options,
             ulimits, shm_size (MiB), read_only (the rootfs), init,
             group_add, oom_score_adj, tmpfs, and healthcheck start_period
             and disable. A driver that cannot apply one refuses the
             create rather than dropping it.
    * 1.54 - Add an environment value of null (the image's variable is
             removed); commit message, author, changes and pause; stop
             signal; execute detach; put_archive copy_uidgid and
             no_overwrite_dir_non_dir; a contents mount's mode, uid and
             gid; and [volume] max_contents_size.
    * 1.55 - Stop reporting usage on a schedule. size_rw and
             size_measured_at are measured when asked (size=true on list
             and show) and are null otherwise; raw stats are read from the
             node when asked, with interval (1-5 s) for two readings that
             far apart. Nothing is kept from reports any more.
    * 1.56 - Add GET /v1/hosts/{host}/stats: a reading of every container,
             capsule and (asked for) capsule container on a host in one
             call, with owner, allocation and type; a capsule container
             names its capsule and says its allocation is counted there.
             Policy host:stats, admin or the service role.
    * 1.57 - execute takes timeout: seconds to wait for a run command,
             up to [api] max_execute_timeout (300 by default). The RPC
             waits that long plus a margin rather than the global
             rpc_response_timeout. Without it, [docker] execute_timeout
             or [container_driver] cri_exec_timeout as before.
    * 1.58 - A command run and waited for (execute run=true, and the
             capsule execute) answers stdout and stderr apart, beside
             output, with stdout_encoding/stderr_encoding (utf-8, or
             base64 for bytes that are not UTF-8, which used to fail the
             request), and output_truncated/output_replaced naming the
             streams cut at [compute] exec_output_limit or not UTF-8. The
             X-Zun-Output-Truncated and X-Zun-Output-Replaced headers say
             the same to callers of any version.
    * 1.59 - execute stream=true (with run=true, not interactive or
             detach) starts nothing and waits for nothing: it answers an
             exec_id and a proxy_url at once, and the command starts when
             a websocket client connects there (v5.channel.k8s.io frames:
             0 stdin, 1 stdout, 2 stderr, 3 a Status at the end, 255 to
             close stdin). stdin=true opens stdin. timeout, if given, is
             enforced by the proxy. The capsule execute takes the same.
    * 1.60 - A host reports capsule_runtimes beside runtimes: the runtimes
             a capsule can name there, which come from the capsule driver
             (containerd's CRI handlers) rather than the container driver
             (dockerd's daemon.json), and which the scheduler now places a
             capsule's runtime by. null for a host whose zun-compute has
             not reported them yet; such a host is judged by runtimes.
    * 1.61 - A capsule's initContainers are held to the same fields as its
             containers, and securityContext takes privileged, allowed by
             the capsule:create:privileged policy rule (admin by default).
    * 1.62 - An init container takes restartPolicy: Always, which makes it a
             native sidecar, as in a pod. A failed init container under
             OnFailure or Always is run again with back-off instead of
             failing the capsule.
    * 1.63 - PATCH /v1/containers/{id} takes labels, which replace those of
             the container, in any state of it. They are the labels zun
             answers, filters and meters by; the copy the container runtime
             was given at creation is not changed. Refused below 1.63.
    * 1.64 - A mount of POST /v1/containers takes volume_type, the Cinder
             volume type a volume made from a size is made with. Refused
             below 1.64, and for a mount that makes no volume.
    * 1.65 - Add restart_count, oom_killed and finished_at to the
             container: how often the runtime started it again under its
             restart policy, whether its process last ended for want of
             memory (null where the runtime cannot tell), and when it last
             ended.
    * 1.66 - Add health_log and failing_streak to the container: the last
             five checks its healthcheck made -- when each began and
             ended, what it returned and what it printed -- and how many
             in a row have failed.
    * 1.67 - Add stream to the attach of a container: where zun-wsproxy
             carries the session in the framing of a streamed exec, in
             which the input can be ended and the output still read.
    * 1.68 - Add tty, user and workdir to a streamed execute, and
             environment to its body: the command on a terminal, as a
             user, in a directory, with variables set.
    * 1.69 - Add restart_policy to the update of a container: the
             policy changed where it runs, without making it again.
    * 1.70 - Attach to a container as a stream before it is started, so
             that its first output is carried.
    * 1.71 - Resize the terminal of a container that is not started yet;
             stop one that is between two restarts.
    * 1.72 - Add attach_at_start to a mount: the volume is attached when
             the container starts, and may be another's until then.
    * 1.73 - Add disk to the requests of a capsule's container, and
             subPath to its volumeMounts. readOnly of a volumeMount, taken
             and ignored until now, is applied.
    * 1.74 - A capsule container's command and args are a pod's: the
             image's ENTRYPOINT and CMD. Gated: an older version keeps
             both in place of the CMD.
    * 1.75 - Add registry to a capsule's container: whose credential its
             image is pulled with.
    * 1.76 - Add image_size and image_pulls to the quotas: how large an
             image may be, and how many a host pulls at once.
    * 1.77 - Add the share to a container's mounts: a Manila share of the
             project, mounted in the container by its ID.
    * 1.78 - Attach as a stream to a container made without input, and
             read a container's logs with its two streams apart.
    * 1.79 - Add hostAliases and dnsConfig to a capsule's spec: names for
             its hosts file and options for its resolver.
    * 1.80 - Add stat_only to get_archive: what is at a path, without
             reading it. An archive too large to be answered is a 413.
    * 1.81 - Add host_status to containers and capsules, and fenced and
             fenced_at to services.
    * 1.82 - Add fields to the listings of containers and capsules: the
             columns asked for, read alone.
    * 1.83 - Add host and labels to what the listing of capsules can be
             asked for, as the listing of containers already could.
    * 1.84 - Add cleaned and moves_to_clean to services, if_cleaned to
             force_down, and a policy of its own for taking forced_down
             off.
    * 1.85 - Add POST and DELETE /v1/capsules/<id>/evacuate and
             GET /v1/moves: a capsule is made again on another host after
             its own lost power.
    * 1.86 - Add client_token to the creation of a capsule: a second
             with the token of one the project has is refused with 409
             capsule.duplicate-client-token and that capsule's uuid.
    * 1.87 - Add address_placeholders to a capsule's spec: marks the
             caller left where the pod's own addresses go, filled in the
             variables, commands and arguments its containers start with.
    * 1.88 - Add failed_container to a capsule: the container it failed
             on, by the name the template gave it; null when the failure
             was not one container's.
    * 1.89 - Add terminationGracePeriodSeconds to a capsule's spec and
             grace_period to its delete: the seconds its containers are
             given to stop by themselves.
    * 1.90 - Add host_heartbeat_interval to the listing of capsules: the
             seconds between two heartbeats of the hosts of the capsules
             listed, the longest of them.
    * 1.91 - Add mounts to a container shown by itself: which volume it
             has at which path.
    * 1.92 - Add mounts to the listing of containers; a volume made for
             a container and given as source to another is handed on,
             and deleted with the last container that has it.
    * 1.93 - attach_at_start applies to a volume made from a size too:
             a stopped container lets go of it as of one given as
             source.

    ⚠️ The fields this fork adds are served to every caller rather than
    gated on the requested version: a client asking for 1.40 still receives
    started_at, and a 1.40 capsule template still accepts a runtime. The
    numbers above record when a field appeared, which is what a reader of
    this list needs; they are not a promise that an older version behaves
    as it did before the field existed. Anything that must not change
    shape under an old client has to be gated where it is served, and of
    these only 1.74, 1.75, 1.79 and 1.80 are.
"""

BASE_VER = '1.1'
CURRENT_MAX_VER = '1.93'


class Version(object):
    """API Version object."""

    string = 'OpenStack-API-Version'
    """HTTP Header string carrying the requested version"""

    min_string = 'OpenStack-API-Minimum-Version'
    """HTTP response header"""

    max_string = 'OpenStack-API-Maximum-Version'
    """HTTP response header"""

    service_string = 'container'

    def __init__(self, headers, default_version, latest_version,
                 from_string=None):
        """Create an API Version object from the supplied headers.

        :param headers: webob headers
        :param default_version: version to use if not specified in headers
        :param latest_version: version to use if latest is requested
        :param from_string: create the version from string not headers
        :raises: webob.HTTPNotAcceptable
        """
        if from_string:
            (self.major, self.minor) = tuple(int(i)
                                             for i in from_string.split('.'))

        else:
            (self.major, self.minor) = Version.parse_headers(headers,
                                                             default_version,
                                                             latest_version)

    def __repr__(self):
        return '%s.%s' % (self.major, self.minor)

    @staticmethod
    def parse_headers(headers, default_version, latest_version):
        """Determine the API version requested based on the headers supplied.

        :param headers: webob headers
        :param default_version: version to use if not specified in headers
        :param latest_version: version to use if latest is requested
        :returns: a tuple of (major, minor) version numbers
        :raises: webob.HTTPNotAcceptable
        """

        version_hdr = headers.get(Version.string, default_version)

        try:
            version_service, version_str = version_hdr.split()
        except ValueError:
            raise exc.HTTPNotAcceptable(_(
                "Invalid service type for %s header") % Version.string)

        if version_str.lower() == 'latest':
            version_service, version_str = latest_version.split()

        if version_service != Version.service_string:
            raise exc.HTTPNotAcceptable(_(
                "Invalid service type for %s header") % Version.string)
        try:
            version = tuple(int(i) for i in version_str.split('.'))
        except ValueError:
            version = ()

        if len(version) != 2:
            raise exc.HTTPNotAcceptable(_(
                "Invalid value for %s header") % Version.string)
        return version

    def is_null(self):
        return self.major == 0 and self.minor == 0

    def matches(self, start_version, end_version):
        if self.is_null():
            raise ValueError

        return start_version <= self <= end_version

    def __lt__(self, other):
        if self.major < other.major:
            return True
        if self.major == other.major and self.minor < other.minor:
            return True
        return False

    def __gt__(self, other):
        if self.major > other.major:
            return True
        if self.major == other.major and self.minor > other.minor:
            return True
        return False

    def __eq__(self, other):
        return self.major == other.major and self.minor == other.minor

    def __le__(self, other):
        return self < other or self == other

    def __ne__(self, other):
        return not self.__eq__(other)

    def __ge__(self, other):
        return self > other or self == other
