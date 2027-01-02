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

import calendar
import collections
from concurrent import futures
import contextlib
import datetime
import errno
import functools
import io
import os
import posixpath
import re
import time
import shutil
import socket
import tarfile
import types

from docker import errors
from docker import types as docker_types
from oslo_concurrency import lockutils
from oslo_log import log as logging
from oslo_utils import excutils
from oslo_utils import fileutils
from oslo_serialization import jsonutils
from oslo_utils import timeutils
from oslo_utils import units
from oslo_utils import uuidutils
import psutil
import requests
import tenacity

from zun.common import consts
from zun.common import context as zun_context
from zun.common import exception
from zun.common.i18n import _
from zun.common import utils
from zun.common.utils import check_container_id
from zun.compute import container_actions
import zun.conf
from zun.container.docker import held_stop
from zun.container.docker import host
from zun.container.docker import utils as docker_utils
from zun.container import driver
from zun.container import orphan
from zun.image import driver as img_driver
from zun.image import guard as image_guard
from zun.network import network as zun_network
from zun.network import neutron
from zun import objects
from zun.volume import at_start

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)
ATTACH_FLAG = "/attach/ws?logs=0&stream=1&stdin=1&stdout=1&stderr=1"
# The same stream with nothing going the other way. A container created
# without a terminal has no stdin to attach to and refuses the session
# above; it still writes output, and this is how that output is followed.
LOGS_FLAG = "/attach/ws?logs=0&stream=1&stdin=0&stdout=%d&stderr=%d"


#: The CFS period a quota is counted over: the kernel's default, and the
#: one the kubelet and the CRI driver use, so one cpu reads the same on
#: every path.
_CPU_PERIOD_US = 100000
#: The smallest quota docker accepts (1ms); below it the create fails.
_CPU_QUOTA_MIN_US = 1000


def _default_ulimits():
    """[docker] default_ulimits as {name: (soft, hard)}."""
    limits = {}
    for entry in CONF.docker.default_ulimits:
        name, _eq, values = entry.partition('=')
        soft, _colon, hard = values.partition(':')
        limits[name] = (int(soft), int(hard or soft))
    return limits


def _cpu_limits(cpu):
    """What docker is told for a container's cpu.

    Shares are always sent: they are what the host divides contended CPU
    by. A quota is added only where the operator asked for a hard limit
    ([docker] cpu_hard_limit). Create and update both go through here, so
    a resize cannot quietly drop the ceiling a create set.
    """
    limits = {'cpu_shares': int(1024 * cpu)}
    if CONF.docker.cpu_hard_limit:
        limits['cpu_period'] = _CPU_PERIOD_US
        limits['cpu_quota'] = max(_CPU_QUOTA_MIN_US,
                                  int(round(cpu * _CPU_PERIOD_US)))
    return limits


def _has_readings(res):
    """Whether docker's stats answer carries the counters of a live container.

    For a container that is not running docker still answers, but with the
    system CPU counter and every memory figure missing.
    """
    cpu = (res or {}).get('cpu_stats') or {}
    memory = (res or {}).get('memory_stats') or {}
    return ('system_cpu_usage' in cpu and 'usage' in memory and
            'limit' in memory)


def is_not_found(e):
    """Whether the daemon answered that it has no such thing.

    By the status it answered with. Its words carry the URL that was
    asked, and with it the container's id: "404" anywhere in them made
    every error about a container with those digits in its id -- one in
    sixty-odd -- read as the container being gone. Only an error that is
    carried on as text is read, and then for the status its text begins
    with.
    """
    status = getattr(e, 'status_code', None)
    if isinstance(status, int):
        return status == 404
    return '404 Client Error' in str(e)


def is_not_connected(e):
    # Test the following exception:
    #
    #   500 Server Error: Internal Server Error ("container XXX is not
    #   connected to the network XXX")
    #
    # Note(hongbin): Docker should response a 4xx instead of 500. This looks
    # like a bug from docker side: https://github.com/moby/moby/issues/35888
    return ' is not connected to the network ' in str(e)


def is_conflict(e):
    conflict_infos = ['not running', 'not paused', 'paused']
    for info in conflict_infos:
        if info in str(e):
            return True
    return False


def handle_not_found(e, context, container, do_not_raise=False):
    if container.status == consts.DELETING:
        return

    if container.auto_remove:
        container.status = consts.DELETED
    else:
        LOG.warning('Container %(uuid)s is gone: %(error)s',
                    {'uuid': container.uuid, 'error': e})
        container.status = consts.ERROR
        container.status_reason = _('The container is missing from the node')
    container.save(context)
    if do_not_raise:
        return

    raise exception.Conflict(message=_(
        "Cannot act on container in '%s' state") % container.status)


@contextlib.contextmanager
def _time_to_start(docker):
    """Have the client wait [docker] start_timeout for what is done here."""
    before = docker.timeout
    docker.timeout = max(CONF.docker.start_timeout,
                         CONF.docker.default_timeout)
    try:
        yield
    finally:
        docker.timeout = before


def wrap_docker_error(function):
    @functools.wraps(function)
    def decorated_function(*args, **kwargs):
        context = args[1]
        container = args[2]
        try:
            return function(*args, **kwargs)
        except exception.DockerError as e:
            if is_not_found(e):
                handle_not_found(e, context, container)
            if is_conflict(e):
                raise exception.Conflict(_("%s") % str(e))
            raise

    return decorated_function


def _counters(res):
    """The fields one reading carries.

    A single sample: the previous-reading fields are left for whoever
    holds the reading before this one -- the caller, or the second
    reading compute takes when asked for an interval. one_shot leaves
    them empty here, and filling them with what docker would have
    sampled a second ago would be a rate over an interval nobody asked
    about.
    """
    cpu = res.get('cpu_stats') or {}
    memory = res.get('memory_stats') or {}
    out = {
        'timestamp': driver.reading_time(res.get('read')),
        'cpu': {
            'total_ns': (cpu.get('cpu_usage') or {}).get('total_usage'),
            'system_ns': cpu.get('system_cpu_usage'),
            'online_cpus': cpu.get('online_cpus'),
        },
        'memory': {
            'usage': memory.get('usage'),
            'limit': memory.get('limit'),
            'cache': _cache_usage(memory),
        },
        'pids': {'current': (res.get('pids_stats') or {}).get('current')},
    }
    networks = res.get('networks') or {}
    if networks:
        out['networks'] = {
            name: {'rx_bytes': v.get('rx_bytes'),
                   'tx_bytes': v.get('tx_bytes'),
                   'rx_packets': v.get('rx_packets'),
                   'tx_packets': v.get('tx_packets')}
            for name, v in networks.items()}
    # Left out rather than zeroed when the runtime only offered the
    # placeholder entries; see stats() for how those are told apart.
    measured = [i for i in
                ((res.get('blkio_stats') or {})
                 .get('io_service_bytes_recursive') or [])
                if i.get('major') or i.get('minor')]
    if measured:
        out['blkio'] = {
            'read_bytes': sum(i['value'] for i in measured
                              if i['op'].lower() == 'read'),
            'write_bytes': sum(i['value'] for i in measured
                               if i['op'].lower() == 'write'),
        }
    return out


def _cache_usage(memory_stats):
    """Page cache inside a container's memory figure.

    Counted as used by the kernel and reclaimable in practice, so what a
    reader means by "memory used" excludes it. The key differs between
    cgroup versions, which is the only reason this is not one lookup.
    """
    stats = (memory_stats or {}).get('stats') or {}
    return (stats.get('total_inactive_file')      # cgroup v1
            or stats.get('inactive_file')         # cgroup v2
            or 0)


def _network_lock(neutron_net_id):
    """One lock per (host, neutron network); provision and release share it."""
    return '%snetwork-%s' % (consts.NAME_PREFIX, neutron_net_id)


# The networks of the creates under way, which dockerd has no container for
# yet. Written and read under the network's lock.
_networks_awaited = collections.Counter()


def _read_only(volmap):
    """Whether an attachment was asked for read-only; absent means no."""
    return bool(getattr(volmap, 'read_only', False))


def _stop_with_signal(docker, container_id, timeout, signal):
    """docker's stop with its own signal (Engine API 1.42, `?signal=`).

    docker-py's stop has no argument for it, so the request is made the
    way docker-py makes its own: the daemon sends the signal, waits the
    timeout, and kills.
    """
    params = {'signal': str(signal)}
    wait = None
    if timeout:
        params['t'] = int(timeout)
        wait = int(timeout)
    # The HTTP call lasts as long as the daemon waits, and more.
    http_timeout = (docker.timeout or 60) + (wait or 10)
    res = docker._post(docker._url('/containers/{0}/stop', container_id),
                       params=params, timeout=http_timeout)
    docker._raise_for_status(res)


def _read_archive(stream, path):
    """The archive docker sends, up to what one may be.

    Counted as it is read and left there: this process has the node's
    memory, and a directory in a container may be larger than that.
    """
    limit = CONF.compute.archive_max_mb * units.Mi
    pieces = (stream if isinstance(stream, types.GeneratorType)
              else iter(lambda: stream.read(units.Mi), b''))
    held, size = [], 0
    for piece in pieces:
        size += len(piece)
        if size > limit:
            stream.close()
            raise exception.ArchiveTooLarge(
                path=path, limit=CONF.compute.archive_max_mb)
        held.append(piece)
    return b''.join(held)


#: The daemon's words for an archive that would write elsewhere than where
#: it is unpacked, which it says with a 500.
_LEADS_OUTSIDE = re.compile(r'invalid (?:entry name|hardlink target) (".*")')


def _put_archive_with(docker, container_id, path, data, copy_uidgid,
                      no_overwrite_dir_non_dir):
    """put_archive with docker's two options, which docker-py cannot send.

    copyUIDGID chowns the files to the container's user (`cp -a`);
    noOverwriteDirNonDir refuses to replace a directory with a file or a
    file with a directory.
    """
    params = {'path': path}
    if copy_uidgid:
        params['copyUIDGID'] = '1'
    if no_overwrite_dir_non_dir:
        params['noOverwriteDirNonDir'] = '1'
    res = docker._put(docker._url('/containers/{0}/archive', container_id),
                      params=params, data=data)
    docker._raise_for_status(res)


def _healthcheck(container):
    """The container's healthcheck in docker-py's shape, or None.

    Stored in seconds (interval, timeout, start_period), handed to docker
    in nanoseconds. `disable` is docker's Test ["NONE"]: the image's own
    HEALTHCHECK is switched off, and nothing replaces it.
    """
    spec = container.healthcheck or {}
    if not spec:
        return None
    if spec.get('disable'):
        return {'test': ['NONE']}
    if not spec.get('test'):
        # Only the capsule path's probes and security context live here.
        return None
    healthcheck = {
        'test': spec.get('test', ''),
        'interval': int(spec.get('interval') or 0) * 10 ** 9,
        'retries': int(spec.get('retries') or 0),
        'timeout': int(spec.get('timeout') or 0) * 10 ** 9,
    }
    if spec.get('start_period'):
        healthcheck['start_period'] = int(spec['start_period']) * 10 ** 9
    return healthcheck


def _merge_image_command(docker, image_repo, container):
    """Fill in the image's ENTRYPOINT and CMD the way docker does.

    The image's CMD is used only when the request names no entrypoint
    (moby's daemon/commit.go, merge()): an entrypoint given on its own
    runs with no arguments, which is also what Kubernetes means by a
    `command:` without `args:`. Filling both whenever either was missing
    handed such an entrypoint the image's CMD as its arguments --
    `docker run --entrypoint echo nginx` printed "nginx -g daemon off;".

    What is filled is what the container records as its command and
    entrypoint, and is passed to docker as given.
    """
    if container.entrypoint:
        return
    image_dict = docker.inspect_image(image_repo)
    config = image_dict.get('Config') or {}
    container.entrypoint = config.get('Entrypoint')
    if not container.command:
        container.command = config.get('Cmd')


class DockerDriver(driver.BaseDriver, driver.ContainerDriver,
                   driver.CapsuleDriver):
    """Implementation of container drivers for Docker."""

    # TODO(hongbin): define a list of capabilities of this driver.
    capabilities = {}
    # The VM of a stopped container is gone, and its volumes' devices
    # with it.
    releases_volumes_of_stopped = True
    # dockerd starts containers by their restart policies when it starts,
    # unless told not to (--restart=false): then whoever told it does.
    daemon_starts_containers = True

    def __init__(self):
        super(DockerDriver, self).__init__()
        self._host = host.Host()
        self._get_host_storage_info()
        self.image_drivers = {}
        for driver_name in CONF.image_driver_list:
            driver = img_driver.load_image_driver(driver_name)
            self.image_drivers[driver_name] = driver

        #: Seen unwired once; acted on at the second consecutive look.
        self._unwired = set()
        #: Terminal sizes asked for before a start, by docker id.
        self._sizes_at_start = collections.OrderedDict()

    def _get_host_storage_info(self):
        host_info = self.get_host_info()
        self.docker_root_dir = host_info['docker_root_dir']
        storage_info = self._host.get_storage_info()
        self.base_device_size = storage_info['default_base_size']
        self.support_disk_quota = self._host.check_supported_disk_quota(
            host_info)

    def load_image(self, image_path=None):
        with docker_utils.docker_client() as docker:
            if image_path:
                with open(image_path, 'rb') as fd:
                    LOG.debug('Loading local image %s into docker', image_path)
                    docker.load_image(fd)

    def inspect_image(self, image):
        with docker_utils.docker_client() as docker:
            LOG.debug('Inspecting image %s', image)
            return docker.inspect_image(image)

    def get_image(self, name):
        LOG.debug('Obtaining image %s', name)
        with docker_utils.docker_client() as docker:
            return docker.get_image(name)

    def delete_image(self, context, img_id, image_driver=None):
        image = self.inspect_image(img_id)['RepoTags'][0]
        if image_driver:
            image_driver_list = [image_driver.lower()]
        else:
            image_driver_list = CONF.image_driver_list
        for driver_name in image_driver_list:
            try:
                image_driver = img_driver.load_image_driver(driver_name)
                if driver_name == 'glance':
                    image_driver.delete_image_tar(context, image)
                elif driver_name == 'docker':
                    image_driver.delete_image(context, img_id)
            except exception.ZunException:
                LOG.exception('Unknown exception occurred while deleting '
                              'image %s', img_id)

    def delete_committed_image(self, context, img_id, image_driver):
        try:
            image_driver.delete_committed_image(context, img_id)
        except Exception as e:
            LOG.exception('Unknown exception occurred while '
                          'deleting image %s: %s',
                          img_id,
                          str(e))
            raise exception.ZunException(str(e))

    def images(self, repo, quiet=False):
        with docker_utils.docker_client() as docker:
            return docker.images(repo, quiet)

    def pull_image(self, context, repo, tag, image_pull_policy='always',
                   driver_name=None, registry=None):
        if driver_name is None:
            driver_name = CONF.default_image_driver

        try:
            image_driver = self.image_drivers[driver_name]
            image, image_loaded = image_driver.pull_image(
                context, repo, tag, image_pull_policy, registry)
            if image:
                image['driver'] = driver_name.split('.')[0]
        except exception.ZunException:
            raise
        except Exception as e:
            LOG.exception('Unknown exception occurred while loading '
                          'image: %s', str(e))
            raise exception.ZunException(str(e))

        return image, image_loaded

    def search_image(self, context, repo, tag, driver_name, exact_match):
        if driver_name is None:
            driver_name = CONF.default_image_driver

        try:
            image_driver = self.image_drivers[driver_name]
            return image_driver.search_image(context, repo, tag,
                                             exact_match)
        except exception.ZunException:
            raise
        except Exception as e:
            LOG.exception('Unknown exception occurred while searching '
                          'for image: %s', str(e))
            raise exception.ZunException(str(e))

    def push_image(self, context, repo, tag, registry, image_driver):
        """Send a committed image to the registry it is named for."""
        try:
            image_driver.push_image(context, repo, tag, registry)
        except Exception as e:
            LOG.exception('Unknown exception occurred while pushing '
                          'image: %s', str(e))
            raise exception.ZunException(str(e))

    def create_image(self, context, image_name, image_driver):
        try:
            img = image_driver.create_image(context, image_name)
        except Exception as e:
            LOG.exception('Unknown exception occurred while creating '
                          'image: %s', str(e))
            raise exception.ZunException(str(e))
        return img

    def upload_image_data(self, context, image, image_tag, image_data,
                          image_driver):
        try:
            image_driver.update_image(context,
                                      image.id,
                                      tag=image_tag)
            # Image data has to match the image format.
            # contain format defaults to 'docker';
            # disk format defaults to 'qcow2'.
            img = image_driver.upload_image_data(context,
                                                 image.id,
                                                 image_data)
        except Exception as e:
            LOG.exception('Unknown exception occurred while uploading '
                          'image: %s', str(e))
            raise exception.ZunException(str(e))
        return img

    def read_tar_image(self, image):
        with docker_utils.docker_client() as docker:
            LOG.debug('Reading local tar image %s ', image['path'])
            try:
                docker.read_tar_image(image)
            except Exception:
                LOG.warning("Unable to read image data from tarfile")

    @staticmethod
    def _storage_opt(container, image):
        """What the container may write, for docker, or None for no size.

        All of its disk, or what its image leaves of it where the disk holds
        that too (disk_holds_image): then in bytes, which is rarely a whole
        number of GiB.
        """
        if not container.disk:
            return None
        left = image_guard.writable(container,
                                    (image or {}).get('packed_size'))
        if left == int(container.disk) * image_guard.GiB:
            return {'size': str(container.disk) + 'G'}
        return {'size': str(left)}

    def create(self, context, container, image, requested_networks,
               requested_volumes):
        with docker_utils.docker_client() as docker:
            network_driver = zun_network.driver(context=context,
                                                docker_api=docker)
            neutron_nets = [net['network'] for net in requested_networks]
            addresses = container.addresses
            try:
                with self._networks_for_create(context, network_driver,
                                               requested_networks):
                    return self._create(context, docker, network_driver,
                                        container, image, requested_networks,
                                        requested_volumes)
            except Exception:
                with excutils.save_and_reraise_exception():
                    self._undo_create(
                        context, docker, network_driver, container,
                        neutron_nets,
                        wired=container.addresses is not addresses)

    def _undo_create(self, context, docker, network_driver, container,
                     neutron_nets, wired):
        """Take back what a create that failed had made on the way.

        The port is made before dockerd is asked for the container, and
        the record of one that failed names no host: its delete never
        comes here. Every create dockerd refused left its ports behind,
        holding addresses, and a network with one on it cannot be
        deleted. Each step on its own, and none raises: the failure of
        the create is what is reported.
        """
        def step(what, call, *args, **kwargs):
            try:
                call(*args, **kwargs)
            except Exception as exc:                        # noqa: BLE001
                LOG.warning('Undoing the create of %(uuid)s: %(what)s: '
                            '%(err)s', {'uuid': container.uuid,
                                        'what': what, 'err': exc})

        if wired:
            for neutron_net in list(container.addresses or {}):
                step('network %s' % neutron_net,
                     network_driver.disconnect_container_from_network,
                     container, neutron_net)
            container.addresses = {}
            if container.container_id:
                # Rarely running by now, and then not for long; ended
                # the same careful way all the same (nothing if it is
                # not running).
                if self._holds_passthrough(context, container):
                    step('end of container %s' % container.container_id,
                         held_stop.end, docker, container.container_id,
                         signal='SIGKILL')
                step('container %s' % container.container_id,
                     docker.remove_container, container.container_id,
                     force=True)
                container.container_id = None
        self._remove_resolv_conf(container)
        step('docker networks', self._release_networks_left_unused,
             context, docker, neutron_nets)

    def _create(self, context, docker, network_driver, container, image,
                requested_networks, requested_volumes):
        name = container.name
        image_repo = utils.image_reference(image['repo'], image['tag'])
        LOG.debug('Creating container with image %(image)s name %(name)s',
                  {'image': image_repo, 'name': name})
        volmaps = requested_volumes.get(container.uuid, [])
        passed = [v for v in volmaps
                  if self.uses_block_passthrough(container, v)]
        binds = self._get_binds(
            context, [v for v in volmaps
                      if not any(v is p for p in passed)])
        block_mounts = self._passthrough_mounts(context, passed)

        _merge_image_command(docker, image_repo, container)
        kwargs = {
            'name': self.get_container_name(container),
            'command': container.command,
            'environment': container.environment,
            'working_dir': container.workdir,
            'labels': container.labels,
            'tty': container.tty,
            'stdin_open': container.interactive,
            'hostname': container.hostname,
            'entrypoint': container.entrypoint,
        }
        # Which user the process runs as. Left out when nothing asked,
        # so the image's own USER still decides -- passing '' would
        # override it with root, which is the opposite of what an
        # unset field means.
        if container.user:
            kwargs['user'] = container.user

        if not self._is_runtime_supported():
            if container.runtime:
                raise exception.ZunException(_(
                    'Specifying runtime in Docker API is not supported'))
            runtime = None
        else:
            runtime = container.runtime or CONF.container_runtime
        # Read before the networks are taken off the list below.
        subnet_resolvers = self._subnet_resolvers(
            context, container, runtime, requested_networks)

        host_config = {}
        host_config['privileged'] = container.privileged
        self._apply_security_context(container, kwargs, host_config)
        host_config['runtime'] = runtime
        # Not in the container's own config as well (docker's `volumes`): a
        # commit makes them volumes of the image, and /etc/resolv.conf below
        # is a file, which containerd refuses to start an image with.
        host_config['binds'] = binds
        if block_mounts:
            host_config['mounts'] = block_mounts
        self._declare_exposed_ports(container, kwargs)
        # Process the first requested network at create time. The rest
        # will be processed after create.
        requested_network = requested_networks.pop()
        security_group_ids = utils.get_security_group_ids(
            context, container.security_groups,
            project_id=container.project_id)
        network_driver.process_networking_config(
            container, requested_network, host_config, kwargs, docker,
            security_group_ids=security_group_ids)
        if container.auto_remove:
            host_config['auto_remove'] = container.auto_remove
        if self._should_limit_memory(container):
            host_config['mem_limit'] = str(container.memory) + 'M'
        if self._should_limit_cpu(container):
            host_config.update(_cpu_limits(container.cpu))
        if isinstance(container, objects.Capsule):
            host_config['ipc_mode'] = 'shareable'
        if container.restart_policy:
            count = int(container.restart_policy['MaximumRetryCount'])
            name = container.restart_policy['Name']
            host_config['restart_policy'] = {'Name': name,
                                             'MaximumRetryCount': count}

        storage_opt = self._storage_opt(container, image)
        if storage_opt:
            host_config['storage_opt'] = storage_opt
        self._apply_flavor_limits(container, host_config)
        if container.cpu_policy == 'dedicated':
            host_config['cpuset_cpus'] = container.cpuset.cpuset_cpus
            host_config['cpuset_mems'] = str(container.cpuset.cpuset_mems)
        # The time unit in docker of heath checking is us, and the unit
        # of interval and timeout is seconds.
        # Handed to docker so it writes them into the container's
        # resolv.conf. Both are needed together: a search domain with
        # an inherited nameserver still has the query forwarded from
        # the host's namespace, where the tenant's DNS is not visible.
        if container.dns:
            host_config['dns'] = container.dns
        if container.dns_search:
            host_config['dns_search'] = container.dns_search
        resolv_conf = self._write_resolv_conf(container,
                                              subnet_resolvers)
        if resolv_conf:
            binds[resolv_conf] = {'bind': '/etc/resolv.conf',
                                  'ro': True}
            host_config['binds'] = binds
        healthcheck = _healthcheck(container)
        if healthcheck:
            kwargs['healthcheck'] = healthcheck
        self._apply_create_options(container, host_config)

        kwargs['host_config'] = docker.create_host_config(**host_config)
        response = docker.create_container(image_repo, **kwargs)
        container.container_id = response['Id']

        addresses = self._setup_network_for_container(
            context, container, requested_networks, network_driver)
        container.addresses = addresses

        response = docker.inspect_container(container.container_id)
        self._populate_container(container, response, force=True)
        container.save(context)
        return container

    def _should_limit_memory(self, container):
        return (container.memory is not None and
                not isinstance(container, objects.Capsule))

    def _should_limit_cpu(self, container):
        return (container.cpu is not None and
                not isinstance(container, objects.Capsule))

    def _is_runtime_supported(self):
        return float(CONF.docker.docker_remote_api_version) >= 1.26

    def unenforceable_limits(self, container):
        """The limits asked for that this container's runtime would drop.

        Docker takes them all and hands them to the runtime; what the
        runtime then does is its own business, and a VM runtime has been
        measured to drop two (see runtimes_dropping_pids_limit and
        runtimes_dropping_shm_size). The operator's default pids limit is
        not something the container asked for, and is not refused.
        """
        runtime = container.runtime
        if not isinstance(runtime, str) or not runtime:
            runtime = CONF.container_runtime
        asked = []
        for field, option, dropping in (
                ('pids_limit', '--pids-limit',
                 CONF.runtimes_dropping_pids_limit),
                ('shm_size', '--shm-size', CONF.runtimes_dropping_shm_size)):
            value = getattr(container, field, None)
            if (isinstance(value, int) and not isinstance(value, bool)
                    and value > 0 and runtime in dropping):
                asked.append((field, option))
        return asked

    def node_support_disk_quota(self, container=None):
        return self.support_disk_quota

    def _apply_security_context(self, container, kwargs, host_config):
        """Translate a capsule's securityContext onto docker's create args.

        The CRI driver has applied this since securityContext arrived; this
        driver never read it, so the same pod spec landed on a docker host
        as root, with a writable root filesystem and every capability the
        image had. What is dropped here is a *tightening*, which is the
        dangerous half of a silent drop.

        Only what was asked for is set, as on the CRI side: a field left
        out means whatever docker does by default, which is what an unset
        securityContext field means in Kubernetes too. The mapping mirrors
        _linux_security_context() field for field:

          runAsUser/runAsGroup        -> user "uid[:gid]" (overrides the
                                         container's own `user`, the less
                                         specific of the two requests)
          fsGroup                     -> group_add, so the process is IN the
                                         group the volume was chowned to
          readOnlyRootFilesystem      -> read_only
          allowPrivilegeEscalation:F  -> security_opt no-new-privileges
          capabilities.add/drop       -> cap_add (filtered by
                                         allowed_capabilities) / cap_drop
          seccompProfile Unconfined   -> security_opt seccomp=unconfined;
                                         RuntimeDefault is docker's default
                                         and needs nothing
        """
        sc = driver.security_context_of(container)
        if not sc:
            return
        security_opt = list(host_config.get('security_opt') or [])

        if sc.get('runAsUser') is not None:
            user = str(int(sc['runAsUser']))
            if sc.get('runAsGroup') is not None:
                user += ':%d' % int(sc['runAsGroup'])
            kwargs['user'] = user
        elif sc.get('runAsGroup') is not None:
            # A group without a user: docker takes "uid:gid" only, and the
            # uid is the image's to decide. Adding the group as supplemental
            # is what a kubelet ends up doing for the process too.
            host_config.setdefault('group_add', []).append(
                str(int(sc['runAsGroup'])))
        if sc.get('fsGroup') is not None:
            host_config.setdefault('group_add', []).append(
                str(int(sc['fsGroup'])))
        if sc.get('readOnlyRootFilesystem'):
            host_config['read_only'] = True
        if sc.get('allowPrivilegeEscalation') is False:
            security_opt.append('no-new-privileges')

        caps = sc.get('capabilities') or {}
        if caps.get('add') or caps.get('drop'):
            # Second line of defence behind the API's validation, the same
            # one the CRI driver keeps: a forbidden capability that reached
            # the stored spec does not reach the runtime. Dropping is never
            # restricted.
            allowed = {c.upper() for c in CONF.allowed_capabilities}
            asked = [str(c).upper() for c in (caps.get('add') or [])]
            add = [c for c in asked if c in allowed]
            refused = [c for c in asked if c not in allowed]
            if refused:
                LOG.warning("refusing capabilities %s on container %s; this "
                            "host allows adding only %s",
                            refused, container.uuid,
                            sorted(allowed) or '(none)')
            if add:
                host_config['cap_add'] = add
            if caps.get('drop'):
                host_config['cap_drop'] = [str(c).upper()
                                           for c in caps['drop']]

        profile = sc.get('seccompProfile') or {}
        kind = profile.get('type')
        if kind == 'Unconfined':
            security_opt.append('seccomp=unconfined')
        elif kind == 'Localhost':
            # Refused at the API; should never arrive. Docker's default is
            # the stricter of the two, and a tenant-named host path is
            # exactly what must not be handed to the runtime.
            LOG.warning("ignoring unsupported Localhost seccomp profile on "
                        "container %s; using docker's default", container.uuid)

        if security_opt:
            host_config['security_opt'] = security_opt

    def _apply_create_options(self, container, host_config):
        """The API 1.53 create options, onto docker's HostConfig.

        Each is passed only when it was asked for, so an unset field keeps
        docker's default rather than being overwritten with an empty one.

        Under the kata runtime every container is its own VM, and the
        options land in different places:

          extra_hosts, init, group_add, ulimits, read_only, tmpfs
              applied by the agent inside the guest, as docker would on the
              host: the container sees exactly what it asked for.
          shm_size
              the size of the /dev/shm mount the guest makes; it is backed
              by the guest's memory, so it cannot exceed what the VM has.
          oom_score_adj
              written for the process in the guest. The host sees the VM's
              shim, not the process, so this does not change which host
              process the host's OOM killer picks -- the VM's own memory
              limit decides that.
        """
        def typed(field, kinds):
            # Only a value of the field's own kind counts, so an object that
            # does not carry the field asks for nothing.
            value = getattr(container, field, None)
            return value if isinstance(value, kinds) else None

        extra_hosts = typed('extra_hosts', (list, tuple))
        if extra_hosts:
            host_config['extra_hosts'] = list(extra_hosts)
        # The one field with a default from the configuration; a limit the
        # container sets itself wins over the default of the same name.
        ulimits = _default_ulimits()
        for u in typed('ulimits', (list, tuple)) or []:
            ulimits[u['name']] = (int(u['soft']), int(u['hard']))
        if ulimits:
            host_config['ulimits'] = [
                docker_types.Ulimit(name=name, soft=soft, hard=hard)
                for name, (soft, hard) in ulimits.items()]
        shm_size = typed('shm_size', int)
        if shm_size:
            host_config['shm_size'] = shm_size * units.Mi
        if typed('read_only', bool):
            host_config['read_only'] = True
        init = typed('init', bool)
        if init is not None:
            host_config['init'] = init
        group_add = typed('group_add', (list, tuple))
        if group_add:
            # After any the security context added (fsGroup, runAsGroup).
            host_config['group_add'] = (
                list(host_config.get('group_add') or []) +
                [str(g) for g in group_add])
        oom_score_adj = typed('oom_score_adj', int)
        if oom_score_adj is not None and not isinstance(oom_score_adj, bool):
            host_config['oom_score_adj'] = oom_score_adj
        tmpfs = typed('tmpfs', dict)
        if tmpfs:
            host_config['tmpfs'] = dict(tmpfs)
        # With a resolver of the container's own the resolv.conf is written
        # here and bind-mounted, and docker leaves it alone -- so the
        # options go into that file (_write_resolv_conf), not to docker.
        dns_options = typed('dns_options', (list, tuple))
        if dns_options and not typed('dns', (list, tuple)):
            host_config['dns_opt'] = list(dns_options)

    def _apply_flavor_limits(self, container, host_config):
        """Translate the flavor limit fields into docker HostConfig.

        Every field is optional; an absent one falls back to the operator
        default where one exists (pids, swap) or to the runtime default.
        The io device caps target the disk backing the docker data root,
        resolved once per driver -- a container cannot name a device, so it
        cannot throttle (or unthrottle) anything but its own rootfs path.
        """
        pids = container.pids_limit
        if pids is None and CONF.docker.default_pids_limit > 0:
            pids = CONF.docker.default_pids_limit
        if pids is not None:
            host_config['pids_limit'] = pids

        host_config['memswap_limit'] = self._memswap_limit(container)

        if container.blkio_weight is not None:
            host_config['blkio_weight'] = container.blkio_weight

        dev = None
        caps = [('device_read_bps', container.device_read_bps),
                ('device_write_bps', container.device_write_bps),
                ('device_read_iops', container.device_read_iops),
                ('device_write_iops', container.device_write_iops)]
        if any(v is not None for _, v in caps):
            dev = self._get_rootfs_device()
        if dev:
            for key, value in caps:
                if value is not None:
                    host_config[key] = [{'Path': dev, 'Rate': value}]

    def owners_held(self):
        with docker_utils.docker_client() as docker:
            return self._get_container_uuids(docker.list_containers())

    def reap_orphans(self, context, min_age, dry_run=False):
        """Reap containerd tasks in the moby namespace dockerd disowns.

        dockerd delegates to containerd but keeps its own record of what it
        asked for, and when that record and the runtime disagree nothing
        reconciles them: a create that failed after the sandbox came up, a
        force-delete that could not clear a stale task (kata does this), a
        data root replaced under a running daemon. The task keeps running --
        with kata, a whole VM -- and `docker ps` shows nothing.

        The authority here is dockerd: an id it cannot inspect belongs to no
        container of ours. Only the moby namespace is looked at; k8s.io is
        the kubelet's and none of our business.

        And then the other way about: what dockerd does know, under a name
        this driver gave, that the records do not put on this host.
        """
        disowned = self._reap_what_dockerd_disowns(
            # dockerd answers before it has every container back after a
            # restart of its own; that it does not know one yet is not to
            # be believed of anything young, even with nothing in flight.
            min_age or CONF.compute.reclaim_orphan_containers_min_age,
            dry_run)
        unrecorded = self._reap_what_no_record_puts_here(
            context, min_age, dry_run)
        return tuple(a + b for a, b in zip(disowned, unrecorded))

    def _reap_what_no_record_puts_here(self, context, min_age, dry_run):
        """Remove dockerd's containers of ours that are not this host's.

        dockerd keeps a container until it is told to remove it, and with
        a restart policy starts it again whenever dockerd itself starts.
        One whose row went while this host was away -- removed by its
        owner, or started again on another host -- is told nothing, and
        stays: running, holding memory, unknown to the scheduler and to
        the quota. Nothing else removes it; the other half of this sweep
        looks only for what dockerd does not know.

        Ours means named as this driver names them. Removed from dockerd
        alone: the ports and the volumes are the row's, wherever it is
        now, and are not touched from here.
        """
        with docker_utils.docker_client() as docker:
            listed = docker.list_containers()
        found = []
        now = time.time()
        for item in listed:
            uuids = self._get_container_uuids([item])
            if not uuids:
                continue
            created = item.get('Created')
            obj = orphan.RuntimeObject(
                item['Id'], now - created if created else None,
                label=uuids[0])
            obj.owner_uuid = uuids[0]
            found.append(obj)

        here = orphan.held_here(
            context, [obj.owner_uuid for obj in found], CONF.host)

        def is_claimed(obj):
            return obj.owner_uuid in here

        def remove(obj):
            with docker_utils.docker_client() as docker:
                docker.remove_container(obj.ident, force=True)

        return orphan.sweep('docker', found, is_claimed, remove, min_age,
                            dry_run=dry_run)

    def _reap_what_dockerd_disowns(self, min_age, dry_run):
        objects_ = []
        try:
            out, _err = utils.execute(
                'ctr', '--namespace', 'moby', 'containers', 'list', '-q',
                run_as_root=True)
        except Exception as e:
            LOG.debug('Orphan sweep skipped, cannot list containerd: %s', e)
            return (0, 0, 0)

        for cid in [line.strip() for line in out.splitlines() if line.strip()]:
            objects_.append(orphan.RuntimeObject(
                cid, self._containerd_age(cid), label=cid[:12]))

        def is_claimed(obj):
            with docker_utils.docker_client() as docker:
                try:
                    docker.inspect_container(obj.ident)
                    return True
                except errors.APIError as e:
                    if is_not_found(e):
                        return False
                    raise

        def remove(obj):
            for args in (('tasks', 'kill', '-s', 'SIGKILL', obj.ident),
                         ('tasks', 'delete', '--force', obj.ident),
                         ('containers', 'delete', obj.ident)):
                try:
                    utils.execute('ctr', '--namespace', 'moby', *args,
                                  run_as_root=True)
                except Exception as e:
                    # A task that is already gone makes the first two fail;
                    # only the last one failing means the record survives.
                    LOG.debug('ctr %(args)s on %(id)s: %(err)s',
                              {'args': args[:2], 'id': obj.label, 'err': e})

        return orphan.sweep('moby', objects_, is_claimed, remove, min_age,
                            dry_run=dry_run)

    @staticmethod
    def _memswap_limit(container, memory=None):
        """What the runtime is told, from the swap the caller asked for.

        The runtime takes memory and swap as one total; nothing above this
        layer should have to know that. A swap of 0 -- the default, because
        most workloads want none -- becomes a total equal to the memory,
        which is how the runtime is told "no swap". -1 stays -1: unlimited
        is a sentinel, not a quantity to add to anything.
        """
        swap = container.swap
        if swap is None:
            swap = CONF.docker.default_swap
        if swap == -1:
            return -1
        memory = memory if memory is not None else container.memory
        try:
            return str(int(memory) + int(swap)) + 'M'
        except (TypeError, ValueError):
            # No memory to add it to; let the runtime keep its own default
            # rather than send it something invented.
            return None

    @staticmethod
    def _containerd_age(cid):
        """Seconds since containerd created this container record."""
        try:
            out, _err = utils.execute(
                'ctr', '--namespace', 'moby', 'containers', 'info', cid,
                run_as_root=True)
            created = jsonutils.loads(out).get('CreatedAt')
            if not created:
                return None
            stamp = timeutils.parse_isotime(created)
            return (timeutils.utcnow(with_timezone=True) -
                    stamp).total_seconds()
        except Exception as e:
            LOG.debug('Cannot read age of containerd container %(id)s: '
                      '%(err)s', {'id': cid, 'err': e})
            return None

    def _apply_volume_io_limits(self, context, container):
        """Cap io on the devices this container's volumes resolve to.

        Ceph will not do this for us: rbd QoS lives in librbd and the local
        attach is krbd, which never enters it. The node is the only place
        left, and the cgroup of the container is the only handle there.

        Written after start, and again on every start: the scope is created
        by the runtime when the container starts and taken away when it
        stops, so an io.max written earlier is not merely stale, it has
        nowhere to live. Failure is logged, never fatal -- a container that
        runs uncapped is a billing question, while one that refuses to start
        because a cgroup file moved is an outage.
        """
        if not container.container_id:
            return
        try:
            volmaps = objects.VolumeMapping.list_by_container(
                context, container.uuid)
        except Exception as e:
            LOG.warning('Cannot list volumes of container %(c)s to apply io '
                        'limits: %(e)s', {'c': container.uuid, 'e': e})
            return

        rules = []
        for volmap in volmaps:
            caps = {'rbps': volmap.read_bps, 'wbps': volmap.write_bps,
                    'riops': volmap.read_iops, 'wiops': volmap.write_iops}
            if not any(v is not None for v in caps.values()):
                continue
            devno = self._volume_device_number(volmap)
            if not devno:
                continue
            terms = ' '.join('%s=%s' % (k, v)
                             for k, v in caps.items() if v is not None)
            rules.append('%s %s' % (devno, terms))
        if not rules:
            return

        scope = ('/sys/fs/cgroup/system.slice/docker-%s.scope/io.max'
                 % container.container_id)
        for rule in rules:
            try:
                utils.execute('sh', '-c',
                              'echo %s > %s' % (rule, scope),
                              run_as_root=True)
                LOG.info('Applied io limits "%(r)s" to container %(c)s',
                         {'r': rule, 'c': container.uuid})
            except Exception as e:
                LOG.warning('Failed to apply io limits "%(r)s" to container '
                            '%(c)s: %(e)s',
                            {'r': rule, 'c': container.uuid, 'e': e})

    @staticmethod
    def _volume_device_number(volmap):
        """MAJ:MIN of the block device behind an attached volume."""
        conn_info = volmap.connection_info
        if not conn_info:
            return None
        try:
            path = jsonutils.loads(conn_info)['data'].get('device_path')
        except Exception:
            return None
        if not path:
            return None
        try:
            st = os.stat(path)
            return '%d:%d' % (os.major(st.st_rdev), os.minor(st.st_rdev))
        except OSError as e:
            LOG.warning('Cannot stat volume device %(p)s: %(e)s',
                        {'p': path, 'e': e})
            return None

    _rootfs_device = None

    def _get_rootfs_device(self):
        """The whole disk behind the docker data root, e.g. /dev/vda.

        Throttle rules must name the disk, not the partition -- the io
        controller matches bios at the disk level and a partition dev_t
        silently matches nothing.
        """
        if self._rootfs_device:
            return self._rootfs_device
        try:
            src, _ = utils.execute(
                'findmnt', '-no', 'SOURCE', '--target',
                CONF.docker.docker_data_root)
            src = src.strip().split('[')[0]
            pk, _ = utils.execute('lsblk', '-no', 'pkname', src)
            pk = pk.strip().splitlines()[0].strip() if pk.strip() else ''
            self._rootfs_device = '/dev/' + pk if pk else src
        except Exception as e:
            LOG.warning('Cannot resolve the docker data root device, '
                        'io device caps will be skipped: %s', e)
            return None
        return self._rootfs_device

    def get_host_default_base_size(self):
        return self.base_device_size

    def _declare_exposed_ports(self, container, kwargs):
        """Tell docker which ports the container says it listens on.

        A declaration and nothing more, as docker's own ``--expose`` is: it
        is recorded, shown by inspect, and opens nothing. What can reach the
        container is decided by its security groups alone. This driver used
        to turn the declaration into a security group of its own with the
        ports open to 0.0.0.0/0 -- one group per container, on the axis
        that costs a cloud-wide recompute, against a default quota of ten --
        which nothing a docker user writes asks for.
        """
        exposed_ports = {}
        if isinstance(container, objects.Container):
            exposed_ports.update(container.exposed_ports or {})
        if isinstance(container, objects.Capsule):
            for member in (list(container.init_containers) +
                           list(container.containers)):
                exposed_ports.update(member.exposed_ports or {})
        if not exposed_ports:
            return
        ports = []
        for port in exposed_ports:
            port, proto = port.split('/')
            ports.append((port, proto))
        kwargs['ports'] = ports

    @contextlib.contextmanager
    def _networks_for_create(self, context, network_driver,
                             requested_networks):
        """Make what networks are missing, and keep them during a create.

        A network made here has no container until dockerd is asked for it,
        a second or more later. A delete on this node in that time found it
        unused and removed it, and the container could not be started.
        """
        awaited = [net['network'] for net in requested_networks]

        def count(step):
            for net in awaited:
                with lockutils.lock(_network_lock(net)):
                    _networks_awaited[net] += step

        count(1)
        try:
            self._provision_network(context, network_driver,
                                    requested_networks)
            yield
        finally:
            count(-1)

    def _provision_network(self, context, network_driver, requested_networks):
        for rq_network in requested_networks:
            # Same lock as the release on delete: without it a container
            # being created here can find the network present, and then
            # find it gone, because the last container on it was removed
            # in between.
            with lockutils.lock(_network_lock(rq_network['network'])):
                network_driver.get_or_create_network(context,
                                                     rq_network['network'])

    def _subnet_resolvers(self, context, container, runtime,
                          requested_networks):
        """Resolvers for a container docker's own resolver cannot serve.

        A container that asked for none, under a runtime that cannot reach
        127.0.0.11 (docker_resolver_runtimes), was left with docker's
        resolv.conf and resolved nothing at all -- under the default
        runtime, kata-qemu, that was every container that did not pass
        --dns. A capsule on the same network was fine, because the CRI
        path hands the sandbox its subnets' dns_nameservers; this gives the
        container the same.

        Empty when the container asked for its own, when docker's resolver
        is within reach, or when no subnet names a resolver.
        """
        if container.dns or runtime is None:
            return []
        if runtime in CONF.docker_resolver_runtimes:
            return []
        neutron_api = neutron.NeutronAPI(context)
        resolvers = []
        for requested in requested_networks:
            subnets = neutron_api.list_subnets(
                network_id=requested['network']).get('subnets', [])
            for subnet in subnets:
                for nameserver in subnet.get('dns_nameservers') or []:
                    if nameserver not in resolvers:
                        resolvers.append(nameserver)
        if not resolvers:
            LOG.warning('Container %s runs under %s, which cannot reach '
                        'docker\'s resolver, and no subnet of its networks '
                        'names one: it will resolve nothing',
                        container.uuid, runtime)
        return resolvers

    def _write_resolv_conf(self, container, subnet_resolvers=None):
        """A resolver the container can actually reach, or None.

        docker puts its own resolver at 127.0.0.11 in the resolv.conf of
        any container on a user-defined network, and keeps whatever was
        asked for as that resolver's upstream. That works when the
        container shares the host's network namespace, because the
        resolver listens there. Under a VM runtime it does not: the
        loopback address inside the guest has nothing behind it, and
        every lookup fails with connection refused -- so a compose file's
        `db` resolves nowhere while the network itself is fine.

        Bind-mounting the file is docker's own answer to this: a mount at
        /etc/resolv.conf makes it leave the file alone. The address
        written here does not have to be one that answers, because OVN
        intercepts the query whatever it is addressed to; what matters is
        that it is reachable from inside the guest, which 127.0.0.11 is
        not.

        The container's own resolvers when it asked for some, else those of
        its subnets when docker's resolver is out of its reach
        (_subnet_resolvers). With neither there is nothing better than
        docker's own arrangement to offer.
        """
        servers = container.dns or subnet_resolvers
        if not servers:
            return None
        directory = os.path.join(CONF.state_path, 'resolv',
                                 container.uuid)
        fileutils.ensure_tree(directory)
        path = os.path.join(directory, 'resolv.conf')
        lines = ['nameserver %s' % server for server in servers]
        if container.dns_search:
            lines.append('search %s' % ' '.join(container.dns_search))
        # A service name is one label, and it must be tried in the search
        # domain before it is tried whole. ndots is the number of dots a
        # name needs to be tried whole *first*, so it is 1, not 0: with 0,
        # `web` went to the public DNS as a top-level name, which exists
        # and answers 127.0.53.53, and a compose service named web was
        # unreachable by its own name (measured in alpine, 2026-09-15:
        # ndots:0 gave 127.0.53.53, ndots:1 gave web.<search domain>).
        # Written out rather than left to the default, so the file says
        # which way round it is.
        lines.append('options ndots:1')
        # The container's own options last: the resolver takes the last
        # value given for an option, so an ndots asked for replaces ours.
        dns_options = getattr(container, 'dns_options', None)
        if isinstance(dns_options, (list, tuple)) and dns_options:
            lines.append('options %s' % ' '.join(dns_options))
        with open(path, 'w') as handle:
            handle.write('\n'.join(lines) + '\n')
        os.chmod(path, 0o644)
        return path

    def _remove_resolv_conf(self, container):
        """Take the file away with the container that used it."""
        directory = os.path.join(CONF.state_path, 'resolv', container.uuid)
        try:
            shutil.rmtree(directory, ignore_errors=True)
        except Exception as exc:                            # noqa: BLE001
            LOG.warning('could not remove %s: %s', directory, exc)

    def uses_block_passthrough(self, container, volume_mapping):
        """A Cinder volume of a plain container under a listed runtime.

        Capsule members are left on the node mount: their volumes are shared
        between the members, which a device plugged into one VM cannot be.
        So is a volume already mounted on the node (see the volume driver's
        is_node_mounted): the attach decided, and only a new attach changes
        it.
        """
        return (volume_mapping.volume_provider == 'cinder' and
                isinstance(container, objects.Container) and
                self._runtime_of(container) in
                CONF.volume.block_passthrough_runtimes and
                not self._get_volume_driver(volume_mapping).is_node_mounted(
                    None, volume_mapping))

    def _holds_passthrough(self, context, container):
        """Whether ending `container` must wait for its VM to let go.

        A container with a passed-through volume is ended through
        held_stop, never by dockerd's kill: see that module for why.
        """
        if (not isinstance(container, objects.Container) or
                self._runtime_of(container) not in
                CONF.volume.block_passthrough_runtimes):
            return False
        return any(self.uses_block_passthrough(container, volmap)
                   for volmap in objects.VolumeMapping.list_by_container(
                       context, container.uuid))

    def _stand_in_for_volumes_let_go(self, context, container):
        """Have what stands for a volume that waits for a start be there.

        dockerd mounts all of a container to copy into any of it, and a
        bind source that is missing fails the copy, wherever it was to
        go. A stopped container has let go of its volume, and what stood
        for it on the node went with that (or with a reboot, for one not
        started yet). It is the sealed, empty directory a container is
        created on: nothing can be written to it, a copy that names it
        was refused before this, and the attach before the next start
        makes it the volume again.
        """
        if (self._runtime_of(container) not in
                CONF.volume.block_passthrough_runtimes):
            return
        for volmap in objects.VolumeMapping.list_by_container(
                context, container.uuid):
            if (at_start.waiting(volmap) and
                    self.uses_block_passthrough(container, volmap)):
                self._get_volume_driver(volmap).passthrough_source(
                    context, volmap)

    def _refuse_archive_on_passed_volume(self, context, container, path,
                                         data=None):
        """Refuse a copy that names a path on a passed-through volume.

        dockerd copies on the node, where such a volume is an empty
        directory that stands for it: a file put there never reaches the
        volume, and one read from there is not the volume's. Saying so
        beats answering with success and nothing written. An archive put
        above the volume is looked through for members that land on it.
        ⚠️ A path that reaches the volume through a link in the container
        is not seen here; the sealed bind source refuses that one.
        """
        if (self._runtime_of(container) not in
                CONF.volume.block_passthrough_runtimes):
            return
        targets = [
            posixpath.normpath('/' + volmap.container_path.lstrip('/'))
            for volmap in objects.VolumeMapping.list_by_container(
                context, container.uuid)
            if volmap.container_path and
            self.uses_block_passthrough(container, volmap)]
        if not targets:
            return
        base = posixpath.normpath('/' + (path or '').lstrip('/'))
        paths = [base]
        if data:
            try:
                with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                    paths += [posixpath.normpath(
                        posixpath.join(base, name.lstrip('/')))
                        for name in archive.getnames()]
            except (tarfile.TarError, EOFError, OSError, TypeError):
                pass
        for target in targets:
            under = target.rstrip('/') + '/'
            for candidate in paths:
                if candidate == target or candidate.startswith(under):
                    raise exception.Invalid(_(
                        'Files cannot be copied to or from %(path)s: '
                        '%(target)s is a volume, which only the container '
                        'itself reads and writes. Copy to a path outside '
                        'the volume and move the files with a command run '
                        'in the container.') %
                        {'path': candidate, 'target': target})

    def _passthrough_mounts(self, context, volmaps):
        """Bind mounts the Kata runtime turns into the volumes' devices.

        ⚠️ Mounts, not binds. dockerd makes a missing bind source as an
        empty directory; a missing mount source it refuses, at create and
        at every start. The source is on tmpfs, so after a reboot a
        container whose volume has not been connected again does not start
        -- instead of starting with the empty directory shared in, the
        workload writing to the node.
        """
        mounts = []
        for volmap in volmaps:
            volume_driver = self._get_volume_driver(volmap)
            source = volume_driver.passthrough_source(context, volmap)
            mounts.append(docker_types.Mount(
                target=volmap.container_path, source=source, type='bind',
                read_only=_read_only(volmap)))
        return mounts

    def _prepare_passthrough_volumes(self, context, container):
        """Register the passed-through volumes again before the VM starts."""
        if (self._runtime_of(container) not in
                CONF.volume.block_passthrough_runtimes):
            return
        volmaps = objects.VolumeMapping.list_by_container(context,
                                                          container.uuid)
        for volmap in volmaps:
            if self.uses_block_passthrough(container, volmap):
                self._get_volume_driver(volmap).prepare_passthrough(
                    context.elevated(), volmap)

    def _get_binds(self, context, requested_volumes):
        binds = {}
        for volume in requested_volumes:
            volume_driver = self._get_volume_driver(volume)
            source, destination = volume_driver.bind_mount(context, volume)
            binds[source] = {'bind': destination,
                             'mode': 'ro' if _read_only(volume) else 'rw'}
        return binds

    def _setup_network_for_container(self, context, container,
                                     requested_networks, network_driver):
        security_group_ids = utils.get_security_group_ids(
            context, container.security_groups,
            project_id=container.project_id)
        addresses = {}
        if container.addresses:
            addresses = container.addresses
        for network in requested_networks:
            if network['network'] in addresses:
                # This network is already setup so skip it
                continue

            addrs = network_driver.connect_container_to_network(
                container, network, security_groups=security_group_ids)
            addresses[network['network']] = addrs

        return addresses

    def delete(self, context, container, force):
        neutron_nets = list((container.addresses or {}).keys())
        with docker_utils.docker_client() as docker:
            try:
                network_driver = zun_network.driver(context=context,
                                                    docker_api=docker)
                self._cleanup_network_for_container(container, network_driver)
                if container.container_id:
                    if self._holds_passthrough(context, container):
                        # rm -f is a kill through dockerd (and rebuild is
                        # this delete, forced).
                        held_stop.end(docker, container.container_id,
                                      signal='SIGKILL')
                        force = False
                    docker.remove_container(container.container_id,
                                            force=force)
                self._remove_resolv_conf(container)
            except errors.APIError as api_error:
                if is_not_found(api_error):
                    self._remove_resolv_conf(container)
                    self._release_networks_left_unused(context, docker,
                                                       neutron_nets)
                    return
                if is_not_connected(api_error):
                    return
                raise
            self._release_networks_left_unused(context, docker, neutron_nets)

    def _release_networks_left_unused(self, context, docker, neutron_net_ids):
        """Drop this node's docker network for each one nothing here uses.

        The docker network is this node's wrapper for a neutron network,
        made on demand the first time a container here needs it
        (_provision_network). Its lifetime is that of the containers using
        it: when the last one goes, so does it -- the same way it came.

        That is what makes libnetwork release the subnetpool the IPAM
        driver made for it, and nothing else does. A network never
        removed is a pool never released, and enough of those with one
        name and the driver refuses to make the next, at which point no
        network can be created at all. Measured on a three-node
        deployment: 26 orphan networks and 54 unreleased pools, all
        because removal was left to an admin call nothing ever made.

        dockerd is asked which containers are still on the network,
        rather than the database: the two differ mid-delete, and
        dockerd's answer is the one that decides whether the remove
        would succeed. Under the same lock as provisioning, so a create
        on this node cannot slip in between the check and the remove.

        Everything is asked as the service. The tenant sees only the rows
        of its own project, not those that keep a shared network, and may
        be unable to ask neutron by now: one that deletes its trust right
        after its containers has none to ask with.
        """
        context = zun_context.get_admin_context(all_projects=True)
        for neutron_net_id in neutron_net_ids:
            with lockutils.lock(_network_lock(neutron_net_id)):
                try:
                    inspected = docker.inspect_network(neutron_net_id)
                except errors.APIError as api_error:
                    if is_not_found(api_error):
                        inspected = None
                    else:
                        raise
                if inspected is not None:
                    # ⚠️ Containers has the running ones alone. One that is
                    # stopped, or not started yet, needs the network to
                    # start: dockerd refuses it for ever without.
                    if (inspected.get('Containers') or
                            _networks_awaited[neutron_net_id] or
                            docker.containers(
                                all=True,
                                filters={'network': neutron_net_id})):
                        continue
                    # A neutron network that is gone makes every host's
                    # wrapper of it garbage, whichever host looks first;
                    # nothing shares its pool any more but other garbage.
                    gone = self._neutron_network_is_gone(context,
                                                         neutron_net_id)
                    # Only when this is the last host wrapping it. Removing
                    # the docker network makes kuryr release the subnetpool
                    # -- and that pool is one neutron object shared by every
                    # host's docker network for this subnet. A node-scoped
                    # decision was deleting a cloud-scoped resource: the other
                    # hosts' networks kept the dead pool's id, and every
                    # container start on them failed with "No subnetpools
                    # with {'id': ...} is found" until the network was made
                    # again by hand. Measured in production on 2026-09-01,
                    # two of three hosts at once.
                    elsewhere = [
                        row.host for row in objects.ZunNetwork.list(
                            context,
                            filters={'neutron_net_id': neutron_net_id})
                        if row.host != CONF.host]
                    if elsewhere and not gone:
                        LOG.info('Kept docker network %s: nothing on this '
                                 'host uses it, but %s still wrap it and '
                                 'share its address pool',
                                 neutron_net_id, sorted(set(elsewhere)))
                        continue
                    try:
                        docker.remove_network(neutron_net_id)
                    except errors.APIError as api_error:
                        # The row stays with the network: dropping it would
                        # make the next sweep unable to find what it left.
                        LOG.warning('Could not remove docker network %s: %s',
                                    neutron_net_id, api_error)
                        continue
                    LOG.info('Removed docker network %s: no container on '
                             'this host uses it, and %s',
                             neutron_net_id,
                             'its neutron network is gone' if gone
                             else 'no other host wraps it')
                for row in objects.ZunNetwork.list(
                        context, filters={'neutron_net_id': neutron_net_id,
                                          'host': CONF.host}):
                    row.destroy()

    @staticmethod
    def _host_interfaces_of(container):
        """The host-side interface kuryr made for each of its ports.

        kuryr names the host end of a container's veth pair
        ('tap' + port_id)[:NIC_NAME_LEN] -- tap plus the first eleven
        characters of the neutron port id (kuryr/lib/utils.py).
        """
        ports = sorted({addr['port']
                        for addrs in (container.addresses or {}).values()
                        for addr in addrs or [] if addr.get('port')})
        return [(port_id, ('tap' + port_id)[:14]) for port_id in ports]

    def _assert_wired(self, container):
        """Refuse to call a container started that has no way to speak.

        Measured in production: a container came up on a struggling node
        with every status saying it was fine -- docker said running, the
        neutron port said ACTIVE, the southbound binding said up -- while
        no interface for its port existed on the host, and every packet
        to it went nowhere. Two hours of tracing ended at a missing tap.
        The one witness that does not lie is the interface itself, and
        this process shares the host's network namespace and can look.
        """
        if not CONF.docker.verify_wiring:
            return
        deadline = time.time() + CONF.docker.verify_wiring_timeout
        for port_id, ifname in self._host_interfaces_of(container):
            while not os.path.exists('/sys/class/net/' + ifname):
                if time.time() >= deadline:
                    raise exception.ZunException(_(
                        'the container started but its network was never '
                        'wired: no host interface %(ifname)s exists for '
                        'port %(port)s') % {'ifname': ifname,
                                            'port': port_id})
                time.sleep(0.5)

    def _watch_wiring(self, container):
        """Say so when a running container's wiring has gone.

        Detection only, on the second consecutive miss: the interface can
        be mid-flight for a moment, but one that stays gone means the
        container is a black hole -- fine in every status and reachable
        by no packet. The record keeps Running, because docker is not
        wrong about the process; the reason field carries the truth.
        """
        if not CONF.docker.verify_wiring:
            return
        missing = [ifname for _port, ifname
                   in self._host_interfaces_of(container)
                   if not os.path.exists('/sys/class/net/' + ifname)]
        if not missing:
            self._unwired.discard(container.uuid)
            return
        if container.uuid not in self._unwired:
            self._unwired.add(container.uuid)
            return
        reason = _('the container is running but not wired to its network')
        if container.status_reason != reason:
            container.status_reason = reason
            container.save()
        LOG.error('Container %(uuid)s is running but not wired: %(gone)s '
                  'missing on this host',
                  {'uuid': container.uuid, 'gone': missing})

    def _neutron_network_is_gone(self, context, neutron_net_id):
        """True only when neutron says the network does not exist.

        Not knowing is not the same as gone: a neutron that cannot be asked
        answers False, and the wrapper is kept for a sweep that can ask.
        """
        try:
            neutron.NeutronAPI(context).get_neutron_network(neutron_net_id)
        except exception.NetworkNotFound:
            return True
        except Exception as exc:
            LOG.warning('Cannot tell whether neutron network %s still '
                        'exists: %s', neutron_net_id, exc)
        return False

    def reclaim_stale_networks(self, context):
        """Sweep this node's docker networks for ones left behind.

        The wrapper for a neutron network is made when the first container
        here needs it and removed when the last one leaves -- on the delete
        path. A delete that failed before it got there, or a neutron
        network the tenant removed while the wrapper sat empty, leaves the
        wrapper standing with nothing to remove it: dockerd keeps it, and
        with it the address pool kuryr made. Measured on one node: two
        wrappers for compose networks whose neutron networks had been gone
        for two days, each holding a pool. The same decision the delete
        path makes, applied to everything this node recorded.
        """
        rows = objects.ZunNetwork.list(context, filters={'host': CONF.host})
        neutron_net_ids = sorted({row.neutron_net_id for row in rows
                                  if row.neutron_net_id})
        if not neutron_net_ids:
            return
        with docker_utils.docker_client() as docker:
            self._release_networks_left_unused(context, docker,
                                               neutron_net_ids)

    @wrap_docker_error
    def _cleanup_network_for_container(self, container, network_driver):
        if not container.addresses:
            return
        for neutron_net in container.addresses:
            try:
                network_driver.disconnect_container_from_network(
                    container, neutron_net)
            except errors.APIError as e:
                # Not connected: its start never joined the network, or an
                # earlier delete got this far. The port is released all the
                # same (the network driver does that whatever dockerd
                # says), and the delete goes on to the next network and to
                # the container itself, which would otherwise be left in
                # dockerd with nothing in Zun to remove it.
                if not is_not_connected(e):
                    raise
                LOG.debug('Container %(id)s was not connected to network '
                          '%(net)s',
                          {'id': container.uuid, 'net': neutron_net})

    def check_container_exist(self, container):
        with docker_utils.docker_client() as docker:
            docker_containers = [c['Id']
                                 for c in docker.list_containers()]
            if container.container_id not in docker_containers:
                return False
        return True

    def list(self, context):
        non_existent_containers = []
        with docker_utils.docker_client() as docker:
            docker_containers = docker.list_containers()
            id_to_container_map = {c['Id']: c
                                   for c in docker_containers}
            uuids = self._get_container_uuids(docker_containers)

        local_containers = self._get_local_containers(context, uuids)
        for container in local_containers:
            if container.status in (consts.CREATING, consts.DELETING,
                                    consts.DELETED):
                # Skip populating db record since the container is in a
                # unstable state.
                continue

            container_id = container.container_id
            docker_container = id_to_container_map.get(container_id)
            if not container_id or not docker_container:
                non_existent_containers.append(container)
                continue

            self._populate_container(container, docker_container)

        return local_containers, non_existent_containers

    def heal_with_rebuilding_container(self, context, container, manager):
        if not container.container_id:
            return

        rebuild_status = utils.VALID_STATES['rebuild']
        try:
            if (container.auto_heal and
                    container.status in rebuild_status):
                # A copy: the context is the periodic task's own, shared
                # with every container it heals after this one, and the
                # rebuild goes on with it in a thread of its own.
                context = context.elevated()
                context.project_id = container.project_id
                objects.ContainerAction.action_start(
                    context, container.uuid, container_actions.REBUILD,
                    want_result=False)
                manager.container_rebuild(context, container)
            else:
                LOG.warning("Container %s was recorded in DB but "
                            "missing in docker", container.uuid)
                container.status = consts.ERROR
                msg = "No such container: %s in docker" % \
                      (container.container_id)
                container.status_reason = str(msg)
                container.save(context)
        except Exception as e:
            LOG.warning("heal container with rebuilding failed, "
                        "err code: %s", e)

    def _get_container_uuids(self, containers):
        # The name of Docker container is of the form '/zun-<uuid>'
        name_prefix = '/' + consts.NAME_PREFIX
        uuids = [c['Names'][0].replace(name_prefix, '', 1)
                 for c in containers]
        return [u for u in uuids if uuidutils.is_uuid_like(u)]

    def _get_local_containers(self, context, uuids):
        host_containers = objects.Container.list_by_host(context, CONF.host)
        uuids = list(set(uuids) | set([c.uuid for c in host_containers]))
        containers = objects.Container.list(context,
                                            filters={'uuid': uuids})
        return containers

    #: Containers asked about at a time. The runtime answers for a steady
    #: one in milliseconds; the figure is for the ones it is slow about.
    _SAMPLED_TOGETHER = 16

    def sample_counters(self, context, containers):
        wanted = {c.container_id: c.uuid for c in containers
                  if c.container_id}
        if not wanted:
            return {}

        def read(container_id):
            # A client of its own: one is not shared between threads.
            with docker_utils.docker_client() as docker:
                # one_shot: take the reading and return. Without it
                # docker waits for a second sample so it can fill in
                # precpu, which costs a second per container and is
                # work we do not need -- the caller compares its own
                # readings, or asks compute for two taken an
                # interval apart for every container at once.
                return docker.stats(container_id, decode=False,
                                    stream=False, one_shot=True)

        # Together, and for so long only. dockerd answers in seconds for
        # a container that is being restarted, and asked one after the
        # other a handful of those took the node past the time the API
        # waits for it: every container on it went without a reading.
        pool = futures.ThreadPoolExecutor(
            max_workers=min(self._SAMPLED_TOGETHER, len(wanted)),
            thread_name_prefix='zun-sample')
        asked = {pool.submit(read, container_id): uuid
                 for container_id, uuid in wanted.items()}
        done, late = futures.wait(asked,
                                  timeout=CONF.docker.sample_deadline)
        # Not waited for: what is still out ends by itself, at the
        # client's own timeout at the latest.
        pool.shutdown(wait=False, cancel_futures=True)
        if late:
            LOG.debug('no reading of %(n)d containers within %(s)d '
                      'seconds: %(uuids)s',
                      {'n': len(late), 's': CONF.docker.sample_deadline,
                       'uuids': sorted(asked[f] for f in late)})
        found = {}
        for future in done:
            uuid = asked[future]
            try:
                res = future.result()
            except Exception as exc:                        # noqa: BLE001
                # One container the runtime would not answer about
                # must not cost the others their reading.
                LOG.debug('could not sample %s: %s', uuid, exc)
                continue
            reading = _counters(res)
            if reading['timestamp'] is None:
                # docker's zero time: a stopped container, which it
                # answers with zeros. Not a reading -- a zero cpu
                # counter would claim the counter went back to nothing.
                continue
            found[uuid] = reading
        return found

    def list_local_images(self):
        with docker_utils.docker_client() as docker:
            listed = docker.images(all=False)
        out = []
        for entry in listed:
            image_id = entry.get('Id')
            if not image_id:
                continue
            out.append({
                'id': image_id,
                'tags': entry.get('RepoTags') or [],
                'size': int(entry.get('Size') or 0),
                # docker has no notion of a pinned image; the CRI does.
                'pinned': False,
            })
        return out

    def local_image_id(self, ref):
        with docker_utils.docker_client() as docker:
            try:
                return docker.inspect_image(ref).get('Id')
            except errors.NotFound:
                return None

    def image_disk_path(self):
        return self.docker_root_dir

    def images_in_use(self):
        with docker_utils.docker_client() as docker:
            # all=True: a stopped container is one somebody may start, and
            # its image is what it would start from.
            listed = docker.containers(all=True)
        return {c.get('ImageID') for c in listed if c.get('ImageID')}

    def remove_local_image(self, image_id):
        with docker_utils.docker_client() as docker:
            # ⚠️ By its names and not by its ID. docker refuses the ID of an
            # image more than one repository has, and the same image has a
            # name for every tenant that pulled it through the cache.
            image = docker.inspect_image(image_id)
            for name in ((image.get('RepoTags') or []) +
                         (image.get('RepoDigests') or [])):
                try:
                    docker.remove_image(name)
                except errors.NotFound:
                    # A digest goes with the last tag of its repository.
                    pass
            try:
                # Gone with its last name, unless it had none.
                docker.remove_image(image_id)
            except errors.NotFound:
                pass

    def measure_writable_layers(self, context, containers):
        wanted = {c.container_id: c.uuid for c in containers
                  if c.container_id}
        if not wanted:
            return {}
        with docker_utils.docker_client() as docker:
            # size=True is what makes docker walk each container's upper
            # directory, and it is asked once for the host. SizeRw is the
            # writable layer alone; SizeRootFs would add the image and is
            # deliberately not read.
            listed = docker.containers(all=True, size=True)
        found = {}
        for entry in listed:
            uuid = wanted.get(entry.get('Id'))
            if uuid is None:
                continue
            size = entry.get('SizeRw')
            # docker leaves the key out, or null, for a container that has
            # written nothing. That is a real zero, not an unknown.
            found[uuid] = int(size) if size else 0
        return found

    def update_containers_states(self, context, containers, manager):
        local_containers, non_existent_containers = self.list(context)
        if not local_containers:
            return

        id_to_local_container_map = {container.container_id: container
                                     for container in local_containers
                                     if container.container_id}
        id_to_container_map = {container.container_id: container
                               for container in containers
                               if container.container_id}

        for cid in (id_to_container_map.keys() &
                    id_to_local_container_map.keys()):
            container = id_to_container_map[cid]
            # sync status
            local_container = id_to_local_container_map[cid]
            if local_container.status == consts.RUNNING:
                self._watch_wiring(container)
            if container.status != local_container.status:
                old_status = container.status
                container.status = local_container.status
                if container.status != consts.PAUSED:
                    # The listing gives the state as a word and no exit
                    # code: without asking, the record -- and the update
                    # this save sends -- would carry the code of the run
                    # before, and a delete in the next minute would mean
                    # the real one is never told at all. Asked of one
                    # found running again too: how often the runtime has
                    # restarted it is only in the answer.
                    self._record_exit_code(container)
                if container.save(context, if_unmoved=True) is False:
                    # The list this works from was read before somebody
                    # else wrote the record. Theirs is the later look.
                    LOG.debug('Container %s changed while it was being '
                              'synced; left as it is.', container.uuid)
                    continue
                LOG.info('Status of container %s changed from %s to %s',
                         container.uuid, old_status, container.status)
            elif (container.status == consts.RUNNING and
                  not container.task_state and
                  self._may_be_restarted(container)):
                # Running then and running now says nothing of what
                # happened between: a container its policy restarted in
                # that time looks the same in the listing.
                self._record_exit_code(container)
                if container.obj_what_changed() & {
                        'restart_count', 'exit_code', 'finished_at',
                        'oom_killed', 'started_at'}:
                    if container.save(context, if_unmoved=True) is False:
                        continue
            # sync host
            # Note(kiennt): Current host.
            cur_host = CONF.host
            if container.host != cur_host:
                old_host = container.host
                container.host = cur_host
                container.save(context)
                LOG.info('Host of container %s changed from %s to %s',
                         container.uuid, old_host, container.host)
        for container in non_existent_containers:
            if container.host == CONF.host:
                if container.auto_remove:
                    container.status = consts.DELETED
                    container.save(context)
                    # Its volumes at once; the record when its turn comes.
                    manager.release_volumes_of_removed(context, container)
                else:
                    self.heal_with_rebuilding_container(context, container,
                                                        manager)

    #: What the runtime says of a container that no operation of ours
    #: brought about.
    #: `destroy` for the container made to be removed when it ends: the
    #: runtime removes it a moment after `die`, and asked at the ending
    #: it may still be there.
    _HEARD = ('die', 'start', 'oom', 'health_status', 'destroy')

    def runtime_events(self, since=None):
        """What the containers made here do by themselves, as it happens.

        Yields a dict for each -- uuid, action, time, and for an ending
        the exit code -- until the runtime closes the stream, which it
        does when it stops. Blocks between them.
        """
        with docker_utils.docker_client() as docker:
            stream = docker.events(
                since=int(since) if since else None, decode=True,
                filters={'type': 'container', 'event': list(self._HEARD)})
            for said in stream:
                heard = self._heard(said)
                if heard is not None:
                    yield heard

    @classmethod
    def _heard(cls, said):
        if not isinstance(said, dict):
            return None
        action = (said.get('Action') or said.get('status') or '')
        # `health_status: healthy`, and an exec's events share a prefix
        # with nothing listened for.
        action = action.split(':')[0].strip()
        if action not in cls._HEARD:
            return None
        attributes = (said.get('Actor') or {}).get('Attributes') or {}
        name = attributes.get('name') or ''
        if not name.startswith(consts.NAME_PREFIX):
            return None
        code = attributes.get('exitCode')
        try:
            code = int(code) if code not in (None, '') else None
        except ValueError:
            code = None
        nanos = said.get('timeNano')
        return {'uuid': name[len(consts.NAME_PREFIX):], 'action': action,
                'time': (nanos / 1e9 if nanos else said.get('time')),
                'exit_code': code}

    @staticmethod
    def _may_be_restarted(container):
        policy = getattr(container, 'restart_policy', None) or {}
        return (policy.get('Name') or 'no') != 'no'

    @staticmethod
    def _has_returned(state):
        """Whether the ExitCode the runtime gives is one a run returned.

        Not of a container only created: docker says 0 of it, and it has
        returned nothing. Written down, that 0 was what a container
        removed as it ended had returned, for whoever asked before the
        event telling of the ending had been written: an absent code is
        asked for again, a 0 is taken. Any other code of a created one is
        why its program could not be run: 126 or 127.
        """
        if state.get('Status') == 'created':
            return bool(state.get('ExitCode'))
        return bool(not state.get('Running') or state.get('Restarting'))

    def _record_exit_code(self, container, docker=None):
        """Set exit_code to what the runtime says the process ended with.

        Best effort: a container already gone, or a daemon that does not
        answer, leaves the record as it was.
        """
        try:
            if docker is None:
                with docker_utils.docker_client() as client:
                    response = client.inspect_container(
                        container.container_id)
            else:
                response = docker.inspect_container(container.container_id)
            state = response.get('State') or {}
            if self._has_returned(state):
                container.exit_code = int(state['ExitCode'])
            self._populate_what_the_runtime_did(container, response,
                                                force=True)
        except Exception as e:                              # noqa: BLE001
            LOG.debug('No exit code for %(id)s yet: %(err)s',
                      {'id': container.container_id, 'err': e})

    #: How many containers' last answers are remembered before those
    #: too old to matter are dropped.
    _SHOWN_KEPT = 4096

    def show(self, context, container, wait=None):
        """Bring the record up to date with what the runtime says.

        :param wait: seconds to give the runtime; raises
                     requests.exceptions.Timeout past them. None waits
                     as every other call to the runtime does.
        """
        with docker_utils.docker_client() as docker:
            if container.container_id is None:
                return container

            response = None
            try:
                if wait is None:
                    response = docker.inspect_container(
                        container.container_id)
                else:
                    # inspect_container has no way to be given a time of
                    # its own; this is what it does, with one.
                    response = docker._result(docker._get(
                        docker._url('/containers/{0}/json',
                                    container.container_id),
                        timeout=wait), True)
            except errors.APIError as api_error:
                if is_not_found(api_error):
                    handle_not_found(api_error, context, container,
                                     do_not_raise=True)
                    return container
                raise

            self._populate_container(container, response)
            self._note_shown(container)
            return container

    def _note_shown(self, container):
        shown = self.__dict__.setdefault('_shown_at', {})
        now = time.monotonic()
        if len(shown) >= self._SHOWN_KEPT:
            horizon = now - CONF.docker.show_recent
            for uuid in [u for u, at in shown.items() if at < horizon]:
                del shown[uuid]
        shown[container.uuid] = now

    def show_without_waiting(self, context, container):
        """A show for someone asking, who is not kept behind a start.

        dockerd holds a container's lock for the whole of its start, and
        an inspect asks for the same lock. Where a start boots a VM and
        makes a port that is seconds, at every restart under a policy,
        and whoever asks after a container that keeps failing waits them
        out several times over.

        The runtime is given ``[docker] show_wait``; past it the record
        is returned as it is, which the runtime's events have kept. Only
        for a container the runtime answered for within ``show_recent``:
        one it has said nothing of for longer is waited for, so that a
        runtime that has stopped answering shows as that.
        """
        wait = CONF.docker.show_wait
        seen = self.__dict__.get('_shown_at', {}).get(container.uuid)
        if (not wait or seen is None or
                time.monotonic() - seen > CONF.docker.show_recent):
            return self.show(context, container)
        try:
            return self.show(context, container, wait=wait)
        except requests.exceptions.Timeout:
            LOG.debug('The runtime is busy with container %s; showing '
                      'what its record holds', container.uuid)
            return container

    def format_status_detail(self, status_time):
        try:
            st = datetime.datetime.strptime((status_time[:19]),
                                            '%Y-%m-%dT%H:%M:%S')
        except ValueError as e:
            LOG.exception("Error on parse {} : {}", (status_time, e))
            return

        if st == datetime.datetime(1, 1, 1):
            # return empty string if the time is January 1, year 1, 00:00:00
            return ""

        delta = timeutils.utcnow() - st
        time_dict = {}
        time_dict['days'] = delta.days
        time_dict['hours'] = delta.seconds // 3600
        time_dict['minutes'] = (delta.seconds % 3600) // 60
        time_dict['seconds'] = delta.seconds
        if time_dict['days']:
            return '{} days'.format(time_dict['days'])
        if time_dict['hours']:
            return '{} hours'.format(time_dict['hours'])
        if time_dict['minutes']:
            return '{} mins'.format(time_dict['minutes'])
        if time_dict['seconds']:
            return '{} seconds'.format(time_dict['seconds'])
        return

    def _populate_container(self, container, response, force=False):
        state = response.get('State')
        self._populate_container_state(container, state, force)
        self._populate_what_the_runtime_did(container, response, force)

        config = response.get('Config')
        if config:
            self._populate_hostname_and_ports(container, config)

        hostconfig = response.get('HostConfig')
        if hostconfig:
            container.runtime = hostconfig.get('Runtime')

    @staticmethod
    def _when(stamp):
        """The runtime's timestamp as a naive UTC datetime, or None.

        To the microsecond: the runtime writes nine digits, and the year
        one for a thing that has not happened.
        """
        if not stamp or stamp.startswith('0001-'):
            return None
        try:
            whole, _dot, rest = stamp.rstrip('Z').partition('.')
            fraction = ''.join(c for c in rest[:6] if c.isdigit())
            when = datetime.datetime.strptime(whole[:19],
                                              '%Y-%m-%dT%H:%M:%S')
            if fraction:
                when = when.replace(
                    microsecond=int(fraction.ljust(6, '0')))
            return when
        except ValueError:
            return None

    @staticmethod
    def _same_second(one, other):
        """Whether two moments are one, as far as the record can tell.

        The record keeps whole seconds and gives them back with a zone;
        the runtime's are to the microsecond and without. Compared as
        they come they never match, and a container restarted once would
        be written at every look for ever after.
        """
        if one is None or other is None:
            return one is other
        return (one.replace(tzinfo=None, microsecond=0) ==
                other.replace(tzinfo=None, microsecond=0))

    def _populate_what_the_runtime_did(self, container, response, force):
        """The restarts and the endings nobody asked for.

        Read with the state and under the same condition, so that a
        notification of one says what the others were at that moment.
        """
        if container.task_state and not force:
            return
        state = response.get('State')
        if type(state) is not dict:
            return

        def held(field):
            # A copy sent by an API older than these fields has them
            # unset, and reading an unset field is an error.
            try:
                if not container.obj_attr_is_set(field):
                    return None
            except AttributeError:
                pass
            return getattr(container, field, None)

        count = response.get('RestartCount')
        if isinstance(count, int):
            began = self._when(state.get('StartedAt'))
            ended = held('finished_at')
            if state.get('Running') and not state.get('Restarting') and (
                    count > 0 or (began is not None and ended is not None
                                  and began > ended.replace(tzinfo=None))):
                # Started again by the runtime: when it runs from is when
                # the runtime says, which no operation of ours recorded.
                # Read at every look and not only the one that finds the
                # count gone up: the runtime counts a restart before the
                # next run is up, and that look has the old run's start.
                started = self._when(state.get('StartedAt'))
                if started is not None and not self._same_second(
                        started, held('started_at')):
                    container.started_at = started
            if count != held('restart_count'):
                container.restart_count = count
        # When the run before ended, of one that runs too: docker keeps
        # it through the run after. Read only of one found between runs,
        # it was whatever the last look at such a moment had left -- no
        # end, or an old one -- and after a restart by its owner the end
        # of whatever came before. To the second, as the record keeps
        # it, or it would be written at every look.
        finished = self._when(state.get('FinishedAt'))
        if finished is not None and not self._same_second(
                finished, held('finished_at')):
            container.finished_at = finished
        ended = state.get('Restarting') or not state.get('Running')
        if not ended or finished is None:
            return
        # The runtime is believed when it says yes. Its no is a no only
        # where it can see: a container in its own virtual machine runs
        # out of memory inside it, and the runtime here reports 137 and
        # nothing else (measured, 2026-12-11).
        if state.get('OOMKilled'):
            killed = True
        elif (response.get('HostConfig') or {}).get('Runtime') in (
                None, '', 'runc'):
            killed = False
        else:
            killed = None
        if killed != held('oom_killed'):
            container.oom_killed = killed

    #: How many of a healthcheck's results are kept, and how much of what
    #: each printed: docker's own five, and its own 4096.
    _CHECKS_KEPT = 5
    _CHECK_OUTPUT = 4096

    def _populate_health_checks(self, container, health):
        """The checks the verdict rests on, as the runtime has them.

        The verdict alone says a container is unhealthy and not why. Read
        at every look and written only when it differs, which for a
        container being checked is most looks: the cost is one write a
        minute for such a container, and no notification -- nothing a
        notification reports has moved.
        """
        def held(field):
            try:
                if not container.obj_attr_is_set(field):
                    return None
            except AttributeError:
                pass
            return getattr(container, field, None)

        if type(health) is not dict:
            checks, streak = None, None
        else:
            checks = []
            for check in (health.get('Log') or [])[-self._CHECKS_KEPT:]:
                if type(check) is not dict:
                    continue
                checks.append({
                    'start': check.get('Start'),
                    'end': check.get('End'),
                    'exit_code': check.get('ExitCode'),
                    'output': str(check.get('Output') or '')[
                        :self._CHECK_OUTPUT]})
            streak = health.get('FailingStreak')
            if not isinstance(streak, int):
                streak = None
        # No checks reads back as an empty list, the column's own way of
        # holding nothing; taken for a difference from None, it was a
        # write of the row at every look at a container never checked.
        if (checks or None) != (held('health_log') or None):
            container.health_log = checks
        if streak != held('failing_streak'):
            container.failing_streak = streak

    def _populate_container_state(self, container, state, force):
        if container.task_state and not force:
            # NOTE(hongbin): we don't want to populate container state
            # if another thread is performing task on this container.
            # In this case, task_state will be assigned (which means there is a
            # task performing on this container) and 'force' will be set to
            # False. For example, if this method is called by create,
            # 'force' will be set to True to force refreshing the state.
            # If this method is called by list or show,
            # 'force' will be set to False, in which case we skip
            # refreshing the state if there is a task on this container.
            return

        if not state:
            LOG.warning('Receive unexpected state from docker: %s', state)
            container.status = consts.UNKNOWN
            container.status_reason = _("container state is missing")
            container.status_detail = None
        elif type(state) is dict:
            status_detail = ''
            # The runtime's verdict on the healthcheck the container was
            # created with. None when there is no healthcheck; otherwise
            # docker's own words -- starting, healthy, unhealthy -- which is
            # what a caller waiting for a dependency reads.
            container.health = (state.get('Health') or {}).get('Status')
            self._populate_health_checks(container, state.get('Health'))
            # Recorded whatever the container went on to become: the exit
            # code is what a caller scripts against, and reading it only in
            # the branch that formats a message would lose it for every
            # container that stopped without an error.
            # A container being restarted by its policy is `Running` to
            # docker while it is not: the code it just returned is there
            # to be read, and was being skipped as 0.
            if 'ExitCode' in state and self._has_returned(state):
                container.exit_code = state.get('ExitCode')
            if state.get('Error'):
                if state.get('Status') in ('exited', 'removing'):
                    container.status = consts.STOPPED
                else:
                    status = state.get('Status').capitalize()
                    if status in consts.CONTAINER_STATUSES:
                        container.status = status
                status_detail = self.format_status_detail(
                    state.get('FinishedAt'))
                container.status_detail = "Exited({}) {} ago (error)".format(
                    state.get('ExitCode'), status_detail)
            elif state.get('Paused'):
                container.status = consts.PAUSED
                status_detail = self.format_status_detail(
                    state.get('StartedAt'))
                container.status_detail = "Up {} (paused)".format(
                    status_detail)
            elif state.get('Restarting'):
                container.status = consts.RESTARTING
                container.status_detail = "Restarting"
            elif state.get('Running'):
                container.status = consts.RUNNING
                status_detail = self.format_status_detail(
                    state.get('StartedAt'))
                container.status_detail = "Up {}".format(
                    status_detail)
            elif state.get('Dead'):
                container.status = consts.DEAD
                container.status_detail = "Dead"
            else:
                started_at = self.format_status_detail(state.get('StartedAt'))
                finished_at = self.format_status_detail(
                    state.get('FinishedAt'))
                if started_at == "" and container.status == consts.CREATING:
                    container.status = consts.CREATED
                    container.status_detail = "Created"
                elif (started_at == "" and
                      container.status in (consts.CREATED, consts.RESTARTING,
                                           consts.ERROR, consts.REBUILDING)):
                    pass
                elif started_at != "" and finished_at == "":
                    LOG.warning('Receive unexpected state from docker: %s',
                                state)
                    container.status = consts.UNKNOWN
                    container.status_reason = _("unexpected container state")
                    container.status_detail = ""
                elif started_at != "" and finished_at != "":
                    container.status = consts.STOPPED
                    container.status_detail = "Exited({}) {} ago ".format(
                        state.get('ExitCode'), finished_at)
            if status_detail is None:
                container.status_detail = None
        else:
            state = state.lower()
            if state == 'created' and container.status == consts.CREATING:
                container.status = consts.CREATED
            elif (state == 'created' and
                  container.status in (consts.CREATED, consts.RESTARTING,
                                       consts.ERROR, consts.REBUILDING)):
                pass
            elif state == 'paused':
                container.status = consts.PAUSED
            elif state == 'running':
                container.status = consts.RUNNING
            elif state == 'dead':
                container.status = consts.DEAD
            elif state == 'restarting':
                container.status = consts.RESTARTING
            elif state in ('exited', 'removing'):
                container.status = consts.STOPPED
            else:
                LOG.warning('Receive unexpected state from docker: %s', state)
                container.status = consts.UNKNOWN
                container.status_reason = _("unexpected container state")
            container.status_detail = None

    def _populate_hostname_and_ports(self, container, config):
        # populate hostname only when container.hostname wasn't set
        if container.hostname is None:
            container.hostname = config.get('Hostname')
        # populate ports
        ports = []
        exposed_ports = config.get('ExposedPorts')
        if exposed_ports:
            for key in exposed_ports:
                port = key.split('/')[0]
                ports.append(int(port))
        container.ports = ports

    @check_container_id
    @wrap_docker_error
    def reboot(self, context, container, timeout):
        self._prepare_passthrough_volumes(context, container)
        with docker_utils.docker_client() as docker:
            if self._holds_passthrough(context, container):
                # docker restart ends in dockerd's kill; the start after
                # it is all it adds.
                held_stop.end(docker, container.container_id,
                              grace=timeout, signal=None)
                with _time_to_start(docker):
                    docker.start(container.container_id)
            elif timeout:
                with _time_to_start(docker):
                    docker.restart(container.container_id,
                                   timeout=int(timeout))
            else:
                with _time_to_start(docker):
                    docker.restart(container.container_id)
            container.status = consts.RUNNING
            container.status_reason = None
            network_driver = zun_network.driver(context=context,
                                                docker_api=docker)
            network_driver.on_container_started(container)
            return container

    @check_container_id
    @wrap_docker_error
    def stop(self, context, container, timeout, signal=None):
        with docker_utils.docker_client() as docker:
            if self._holds_passthrough(context, container):
                held_stop.end(docker, container.container_id,
                              grace=timeout, signal=signal)
            elif signal:
                _stop_with_signal(docker, container.container_id, timeout,
                                  signal)
            elif timeout:
                docker.stop(container.container_id,
                            timeout=int(timeout))
            else:
                docker.stop(container.container_id)
            container.status = consts.STOPPED
            container.status_reason = None
            # Read now, as the CRI driver does: otherwise the record keeps
            # the code of the run before until the next sync.
            self._record_exit_code(container, docker)
            network_driver = zun_network.driver(context=context,
                                                docker_api=docker)
            try:
                network_driver.on_container_stopped(container)
            except Exception as e:
                LOG.error('network driver failed on stopping container: %s',
                          str(e))
            return container

    @check_container_id
    @wrap_docker_error
    def start(self, context, container):
        self._prepare_passthrough_volumes(context, container)
        with docker_utils.docker_client() as docker:
            with _time_to_start(docker):
                docker.start(container.container_id)
            self._size_started(docker, container.container_id)
            container.status = consts.RUNNING
            container.status_reason = None
            network_driver = zun_network.driver(context=context,
                                                docker_api=docker)
            try:
                network_driver.on_container_started(container)
                self._assert_wired(container)
            except Exception as e:
                LOG.error('network driver failed on starting container: %s',
                          str(e))
                try:
                    if self._holds_passthrough(context, container):
                        held_stop.end(docker, container.container_id,
                                      grace=5)
                    else:
                        docker.stop(container.container_id, timeout=5)
                    LOG.debug('Stop container successfully')
                    network_driver.on_container_stopped(container)
                    LOG.debug('Network driver clean up successfully')
                except Exception:
                    pass
                container.status = consts.STOPPED
                container.status_reason = _(
                    "failed to configure network: %s") % e
            self._apply_volume_io_limits(context, container)
            return container

    @check_container_id
    @wrap_docker_error
    def pause(self, context, container):
        """Freeze the container.

        ⚠️ Frozen, not released -- and not a difference between runtimes.
        This is the freezer cgroup, which stops processes being scheduled
        and gives nothing back: the memory stays allocated, and under a VM
        runtime the VMM still holds the whole of the guest's. The placement
        claim does not move either. CPU time stops being spent; that is all.

        docker means the same thing by the word, so this is not a divergence
        to fix. It is worth saying twice because a cloud charges for what is
        held, and a tenant reading "pause" may reasonably expect to stop
        paying. What they stop is the work, not the bill.
        """
        with docker_utils.docker_client() as docker:
            docker.pause(container.container_id)
            container.status = consts.PAUSED
            container.status_reason = None
            return container

    @check_container_id
    @wrap_docker_error
    def unpause(self, context, container):
        with docker_utils.docker_client() as docker:
            docker.unpause(container.container_id)
            container.status = consts.RUNNING
            container.status_reason = None
            return container

    @check_container_id
    @wrap_docker_error
    def show_logs(self, context, container, stdout=True, stderr=True,
                  timestamps=False, tail='all', since=None, apart=False):
        """What the container wrote; with `apart`, as [[stream, data], ...]
        in the order written rather than one text (1.78).
        """
        with docker_utils.docker_client() as docker:
            try:
                tail = int(tail)
            except (TypeError, ValueError):
                tail = 'all'

            if since is None or since == 'None':
                since = None
            else:
                try:
                    since = int(since)
                except ValueError:
                    try:
                        since = datetime.datetime.strptime(
                            since, '%Y-%m-%d %H:%M:%S,%f')
                    except Exception:
                        raise
            if apart:
                if isinstance(since, datetime.datetime):
                    since = calendar.timegm(since.utctimetuple())
                if tail != 'all' and tail < 0:
                    tail = 'all'
                return docker_utils.logs_apart(
                    docker, container.container_id, timestamps, tail, since)
            return docker.logs(container.container_id, stdout, stderr,
                               False, timestamps, tail, since)

    @check_container_id
    @wrap_docker_error
    def execute_create(self, context, container, command, interactive=False):
        stdin = True if interactive else False
        tty = True if interactive else False
        with docker_utils.docker_client() as docker:
            create_res = docker.exec_create(
                container.container_id, command, stdin=stdin, tty=tty)
            exec_id = create_res['Id']
            return exec_id

    def execute_detached(self, exec_id):
        """Start an exec and leave it running (docker's `exec -d`)."""
        with docker_utils.docker_client() as docker:
            docker.exec_start(exec_id, detach=True)

    def execute_run(self, exec_id, command, timeout=None):
        timeout = timeout or CONF.docker.execute_timeout
        with docker_utils.docker_client() as docker:
            sock, head = docker_utils.start_exec(docker, exec_id)
            try:
                output = docker_utils.read_exec_output(sock, timeout,
                                                       head=head)
            except socket.timeout:
                self._kill_exec(docker, exec_id)
                raise exception.Conflict(_(
                    "Timeout on executing command: %(command)s did not "
                    "finish within %(timeout)d seconds") %
                    {'command': command, 'timeout': timeout})
            inspect_res = docker.exec_inspect(exec_id)
            return output, inspect_res['ExitCode']

    @staticmethod
    def _kill_exec(docker, exec_id):
        """Kill a command run through exec that was given up on.

        Giving up on the read is not the end of the command: docker has no
        call that stops an exec, so it ran on, in the container whose next
        caller -- a function runtime that serves one call at a time -- then
        competed with it for CPU and memory. containerd has one: docker
        starts each exec as a process of the container's task under the
        exec's own id, in the moby namespace, and a kill there reaches the
        process wherever it lives, inside a kata VM too.

        That kill reaches the exec's own process only. What it started --
        `sleep` under `sh -c 'echo started; sleep 125'` -- is handed to the
        container's init and runs to its end. Where the exec's processes are
        this node's (runc), the exec leads a process group of its own, which
        holds them all, and the group is killed instead.

        Best effort: the caller is told about the timeout either way.
        """
        try:
            inspect = docker.exec_inspect(exec_id)
            if not inspect.get('Running'):
                return
            group = DockerDriver._exec_process_group(docker, inspect)
            if group:
                utils.execute('kill', '-s', 'KILL', '--', '-%d' % group,
                              run_as_root=True)
                return
            utils.execute('ctr', '--namespace', 'moby', 'tasks', 'kill',
                          '--exec-id', exec_id, '-s', 'SIGKILL',
                          inspect['ContainerID'], run_as_root=True)
        except Exception as e:
            LOG.warning('Could not kill exec %(id)s after its timeout, it '
                        'may still be running: %(err)s',
                        {'id': exec_id, 'err': e})

    @staticmethod
    def _exec_process_group(docker, inspect):
        """The process group the exec leads, if it can be killed from here.

        Only for a pid that is a process of this container as this node
        sees it: in the pid namespace of the container's init, one that is
        not this node's own. Under kata the pid docker reports is the
        guest's, and a number that means some other process here is not
        to be signalled. None says the exec is to be killed as before.
        """
        pid = inspect.get('Pid')
        if not pid:
            return None
        try:
            init = docker.inspect_container(
                inspect['ContainerID'])['State']['Pid']
            ns = os.readlink('/proc/%d/ns/pid' % pid)
            if (not init or ns != os.readlink('/proc/%d/ns/pid' % init) or
                    ns == os.readlink('/proc/self/ns/pid')):
                return None
            with open('/proc/%d/stat' % pid) as f:
                # pid (comm) state ppid pgrp ...; comm may hold anything.
                pgrp = int(f.read().rsplit(')', 1)[1].split()[2])
        except (OSError, KeyError, ValueError, IndexError, TypeError,
                errors.APIError):
            return None
        return pgrp if pgrp == pid else None

    @check_container_id
    @wrap_docker_error
    def execute_create_stream(self, context, container, command, stdin,
                              tty=False, user=None, workdir=None,
                              environment=None):
        # Only what was asked for: the daemon's own defaults for the rest.
        asked = {k: v for k, v in (('user', user), ('workdir', workdir),
                                   ('environment', environment)) if v}
        try:
            with docker_utils.docker_client() as docker:
                exec_id = docker.exec_create(
                    container.container_id, command, stdin=stdin,
                    tty=bool(tty), **asked)['Id']
        except exception.DockerError as e:
            # What was asked for is not there to be had -- a user the
            # image has no entry for -- which is the request's fault and
            # was answered as this service's (500, and no reason given).
            refused = re.search(r'400 Client Error.*\("(.*)"\)', str(e),
                                re.S)
            if not asked or refused is None:
                raise
            raise exception.Invalid(refused.group(1))
        # The daemon's address as seen from off this node, like attach's and
        # logs' (see _stream_url): zun-wsproxy starts the exec there.
        scheme = 'https' if self._stream_tls() else 'http'
        target = {'kind': 'docker',
                  'url': '%s://%s:%s' % (scheme,
                                         CONF.docker.docker_remote_api_host,
                                         CONF.docker.docker_remote_api_port),
                  'exec_id': exec_id}
        if tty:
            # On a terminal the daemon sends one stream, unframed, and
            # the proxy has to start the exec saying so.
            target['tty'] = True
        if workdir:
            # So that a start refused over it can be said to be: the
            # runtime's own word for a directory that is not there
            # names no directory.
            target['workdir'] = workdir
        return target

    def attach_stream_target(self, context, container, logs=False):
        """Where zun-wsproxy attaches to a container over the daemon's
        own stream (1.67), which unlike its websocket can end the input
        and go on carrying the output.
        """
        scheme = 'https' if self._stream_tls() else 'http'
        return {'kind': 'docker-attach',
                'url': '%s://%s:%s' % (scheme,
                                       CONF.docker.docker_remote_api_host,
                                       CONF.docker.docker_remote_api_port),
                'container_id': container.container_id,
                'tty': bool(container.tty),
                # What it has written so far, first: for a client that
                # could only attach once the container was running.
                'logs': bool(logs)}

    def execute_kill(self, exec_id):
        with docker_utils.docker_client() as docker:
            self._kill_exec(docker, exec_id)

    def execute_resize(self, exec_id, height, width):
        height = int(height)
        width = int(width)
        with docker_utils.docker_client() as docker:
            try:
                docker.exec_resize(exec_id, height=height, width=width)
            except errors.APIError as api_error:
                if is_not_found(api_error):
                    raise exception.Invalid(_(
                        "no such exec instance: %s") % str(api_error))
                raise

    #: The signals no process outlives: after one the container has
    #: stopped, whatever the runtime has got round to saying.
    _FATAL_SIGNALS = ('NONE', 'KILL', 'SIGKILL', '9')

    @check_container_id
    @wrap_docker_error
    def kill(self, context, container, signal=None):
        with docker_utils.docker_client() as docker:
            if (held_stop.is_kill(signal) and
                    self._holds_passthrough(context, container)):
                held_stop.end(docker, container.container_id,
                              signal='SIGKILL')
            elif signal is None or signal == 'None':
                docker.kill(container.container_id)
            else:
                docker.kill(container.container_id, signal)
            if (str(signal).upper() in self._FATAL_SIGNALS or
                    (str(signal).upper() in self._ENDS_A_PROCESS and
                     self._ended_for_good_within(docker, container,
                                                 self.KILLED_WITHIN))):
                container.status = consts.STOPPED
                container.status_reason = None
            # Any other signal is the process's to handle, and one that
            # handled it is still running. Marked stopped all the same,
            # the next look found it running and that was told as a
            # restart nobody had made (production, 2026-12-11: `docker
            # kill -s USR1` left a die and a start in `docker events`).
            # If it does end, the runtime says so and the record follows.
            return container

    def brings_back(self, container):
        """Whether dockerd will start again a container that has ended.

        Asked by what lets go of a stopped container's volumes, which must
        not while a restart is to come: dockerd makes it without a word
        to this service, which could not attach them first.

        dockerd knows, and says: it decides at the exit, under the
        container's lock, and what it will start again is restarting
        from then on (moby daemon/monitor.go, handleContainerExit). One
        with a policy that is merely exited ended well under
        `on-failure`, has spent its retries, or was ended by its owner.
        Taken by its policy alone, such a one kept its volumes until it
        was deleted: stopped already, a stop of it never reached this
        host. One dockerd cannot be asked about keeps them.

        Not said of a restart of dockerd itself, which starts an
        `always` container again whoever ended it: a host where dockerd
        is left to do that (no --restart=false) has that of a container
        that was stopped as well.
        """
        policy = container.restart_policy or {}
        if (policy.get('Name') or 'no') == 'no':
            return False
        try:
            with docker_utils.docker_client() as docker:
                state = docker.inspect_container(
                    container.container_id).get('State') or {}
        except Exception:
            return True
        return bool(state.get('Running') or state.get('Restarting'))

    #: The signals a process is ended with, as the CRI driver has them:
    #: after one of these the container is looked at for a while, and one
    #: found ended was ended by this kill. Left to be found later, it was
    #: one that had ended by itself, and with a restart policy it kept
    #: its volumes until it was deleted.
    _ENDS_A_PROCESS = frozenset(
        form for name, number in (('TERM', 15), ('INT', 2), ('QUIT', 3))
        for form in (name, 'SIG' + name, str(number)))

    #: Seconds a kill waits for that end. One that takes longer is found
    #: by the next look, as an end of the container's own.
    KILLED_WITHIN = 10

    def _ended_for_good_within(self, docker, container, seconds):
        """Whether the container ends in `seconds` and is not brought back.

        dockerd decides at the exit, under the container's lock, whether
        its restart policy applies: one it will start again is restarting
        from then on, never merely exited. It calls a restart off for the
        container's own stop signal, or for any signal where it has none
        (moby daemon/kill.go), so a TERM may end an `always` container
        for good or for a moment; what dockerd says after tells which.
        """
        deadline = time.monotonic() + seconds
        while True:
            try:
                state = docker.inspect_container(
                    container.container_id).get('State') or {}
            except errors.APIError:
                return False
            if state.get('Restarting'):
                return False
            if not state.get('Running'):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)

    @check_container_id
    @wrap_docker_error
    def update(self, context, container):
        patch = container.obj_get_changes()

        args = {}
        memory = patch.get('memory')
        if memory is not None or 'swap' in patch:
            # The two travel together whichever of them moved: the runtime
            # is told a total, and a total sent without the memory it
            # contains is measured against whatever the runtime still holds.
            memory = memory if memory is not None else container.memory
            args['mem_limit'] = str(memory) + 'M'
            # Recomputed rather than carried: the swap the caller asked for
            # is a quantity of its own and does not change because the
            # memory limit did.
            args['memswap_limit'] = self._memswap_limit(container,
                                                        memory=memory)
        cpu = patch.get('cpu')
        if cpu is not None:
            args.update(_cpu_limits(cpu))
        policy = patch.get('restart_policy')
        if policy:
            # `docker update --restart`: the runtime's to act on from
            # here, running or not, with no need to make it again.
            args['restart_policy'] = {
                'Name': policy['Name'],
                'MaximumRetryCount': int(
                    policy.get('MaximumRetryCount') or 0)}

        with docker_utils.docker_client() as docker:
            return docker.update_container(container.container_id, **args)

    @check_container_id
    def get_websocket_url(self, context, container):
        return self._stream_url(container, ATTACH_FLAG)

    @check_container_id
    def get_logs_url(self, context, container, stdout=True, stderr=True):
        return self._stream_url(container,
                                LOGS_FLAG % (int(bool(stdout)),
                                             int(bool(stderr))))

    @staticmethod
    def _stream_tls():
        """Whether the daemon's remote address is reached over TLS."""
        return bool(not CONF.docker.api_insecure and
                    CONF.docker.ca_file and
                    CONF.docker.key_file and
                    CONF.docker.cert_file)

    def _stream_url(self, container, flag):
        """Where the daemon serves a stream for this container.

        Not the socket the rest of this driver talks over. A stream outlives
        the request that asked for it and is read by zun-wsproxy, which runs
        elsewhere, so it has to be an address that resolves off this node --
        which is why the daemon is told to listen on a port as well.
        """
        protocol = "wss" if self._stream_tls() else "ws"
        version = CONF.docker.docker_remote_api_version
        remote_api_host = CONF.docker.docker_remote_api_host
        remote_api_port = CONF.docker.docker_remote_api_port
        return protocol + "://" + remote_api_host + ":" + remote_api_port \
            + "/v" + version + "/containers/" + container.container_id \
            + flag

    @check_container_id
    @wrap_docker_error
    def resize(self, context, container, height, width):
        with docker_utils.docker_client() as docker:
            height = int(height)
            width = int(width)
            docker.resize(container.container_id, height, width)
            return container

    #: How many sizes are kept for containers not started yet: one that
    #: never is leaves its own behind.
    _SIZES_KEPT = 256

    @check_container_id
    @wrap_docker_error
    def resize_at_start(self, context, container, height, width):
        """The size a terminal is to have from the moment it is there.

        A client sizes a terminal once its start is answered, which is
        seconds after the process began: the network is wired and the
        record saved in between. A program that looks at the size as it
        begins found none. Kept until the start, and set there.
        """
        docker_id = container.container_id
        self._sizes_at_start[docker_id] = (int(height), int(width))
        while len(self._sizes_at_start) > self._SIZES_KEPT:
            self._sizes_at_start.popitem(last=False)
        with docker_utils.docker_client() as docker:
            state = docker.inspect_container(docker_id)['State']
            if state.get('Running'):
                # Started since, and the start may have looked already.
                self._size_started(docker, docker_id)

    def _size_started(self, docker, docker_id):
        size = self._sizes_at_start.pop(docker_id, None)
        if size is None:
            return
        try:
            docker.resize(docker_id, *size)
        except Exception as e:
            # One with no terminal, or over already. Nothing a start
            # should fail for.
            LOG.info('Terminal of %(id)s not sized at its start: %(err)s',
                     {'id': docker_id, 'err': e})

    @check_container_id
    @wrap_docker_error
    def top(self, context, container, ps_args=None):
        """The processes in the container, not the ones around it.

        docker answers this from the host, which is right when the
        container's processes are host processes. Under a VM runtime they
        are not: the only host process is the VMM, so docker returns the
        hypervisor's own command line -- and hands the caller the host's
        memory size, its cpu count and a set of internal paths, none of
        which is theirs and none of which is what they asked for.

        So the question is put inside the container instead, as the CRI
        driver already does. It needs `ps` in the image, and says so when
        there is none rather than returning an empty list of processes.
        """
        with docker_utils.docker_client() as docker:
            if self._runtime_of(container) == 'runc':
                if ps_args is None or ps_args == 'None':
                    return docker.top(container.container_id)
                return docker.top(container.container_id, ps_args)
            argv = (['ps'] + ps_args.split()
                    if ps_args and ps_args != 'None' else ['ps', '-ef'])
            created = docker.exec_create(container.container_id, argv,
                                         stdout=True, stderr=True, tty=False)
            output = docker.exec_start(created['Id'], False, False, False)
            state = docker.exec_inspect(created['Id'])
            text = output.decode('utf-8', 'replace') if output else ''
            if state.get('ExitCode'):
                raise exception.Invalid(_(
                    'Could not list processes in the container: %s')
                    % (text.strip()[:200] or 'ps is not in the image'))
            return driver.process_table(text)

    def _runtime_of(self, container):
        """Which runtime this container was actually given."""
        if not self._is_runtime_supported():
            return 'runc'
        return container.runtime or CONF.container_runtime

    @check_container_id
    @wrap_docker_error
    def get_archive(self, context, container, path, stat_only=False):
        self._refuse_archive_on_passed_volume(context, container, path)
        self._stand_in_for_volumes_let_go(context, container)
        with docker_utils.docker_client() as docker:
            try:
                stream, stat = docker.get_archive(
                    container.container_id, path)
                if stat_only:
                    # It comes in a header, before any of the archive.
                    stream.close()
                    return b'', stat
                return _read_archive(stream, path), stat
            except errors.APIError as api_error:
                if is_not_found(api_error):
                    raise exception.Invalid(_("%s") % str(api_error))
                raise

    @check_container_id
    @wrap_docker_error
    def put_archive(self, context, container, path, data,
                    copy_uidgid=False, no_overwrite_dir_non_dir=False):
        self._refuse_archive_on_passed_volume(context, container, path,
                                              data)
        self._stand_in_for_volumes_let_go(context, container)
        with docker_utils.docker_client() as docker:
            try:
                if copy_uidgid or no_overwrite_dir_non_dir:
                    _put_archive_with(docker, container.container_id, path,
                                      data, copy_uidgid,
                                      no_overwrite_dir_non_dir)
                else:
                    docker.put_archive(container.container_id, path, data)
            except errors.APIError as api_error:
                if is_not_found(api_error):
                    raise exception.Invalid(_("%s") % str(api_error))
                outside = _LEADS_OUTSIDE.search(
                    str(api_error.explanation or ''))
                if outside:
                    raise exception.Invalid(_(
                        'The archive has an entry that leads outside of the '
                        'directory it is copied to: %s') % outside.group(1))
                if 'file name too long' in str(api_error.explanation or ''):
                    raise exception.Invalid(_(
                        'The archive has an entry whose name is too long: a '
                        'file name has at most 255 bytes'))
                raise

    @check_container_id
    @wrap_docker_error
    def stats(self, context, container):
        with docker_utils.docker_client() as docker:
            res = docker.stats(container.container_id, decode=False,
                               stream=False)
            if not _has_readings(res):
                # The record still says Running while a stop or a start is
                # under way, but the container itself is not running; docker
                # then answers with the counters left out. A state the
                # caller can retry from, not a failure of the service.
                raise exception.Conflict(_(
                    'The container is not running, so it has no stats to '
                    'show; try again once it is.'))

            cpu_usage = res['cpu_stats']['cpu_usage']['total_usage']
            system_cpu_usage = res['cpu_stats']['system_cpu_usage']
            previous = res.get('precpu_stats') or {}
            cpu_percent = driver.cpu_percent(
                cpu_usage,
                (previous.get('cpu_usage') or {}).get('total_usage'),
                system_cpu_usage,
                previous.get('system_cpu_usage'),
                res['cpu_stats'].get('online_cpus'))

            # Subtract the Cache Usage from total memory Usage
            mem_usage = (res['memory_stats']['usage']
                         - _cache_usage(res['memory_stats']))
            mem_usage = mem_usage / 1024 / 1024
            mem_limit = res['memory_stats']['limit'] / 1024 / 1024
            mem_percent = float(mem_usage) / float(mem_limit) * 100

            # A VM runtime reports the entries with zero in them rather
            # than leaving them out, and a zero here reads as "the disk was
            # idle" -- a claim nobody measured. Told apart by whether any
            # entry carries a device: real accounting names the device it
            # came from, the placeholder is major 0 minor 0.
            blk_stats = res['blkio_stats']['io_service_bytes_recursive']
            io_read = io_write = None
            measured = [i for i in (blk_stats or [])
                        if i.get('major') or i.get('minor')]
            if measured:
                io_read = io_write = 0
                for item in measured:
                    if item['op'].lower() == 'read':
                        io_read = io_read + item['value']
                    if item['op'].lower() == 'write':
                        io_write = io_write + item['value']

            # Note(hongbin): CNI network won't have this key
            net_stats = res.get('networks', {})
            net_rxb = 0
            net_txb = 0
            for k, v in net_stats.items():
                net_rxb = net_rxb + v['rx_bytes']
                net_txb = net_txb + v['tx_bytes']

            block_io = (driver.NO_VALUE_PAIR if io_read is None
                        else str(io_read) + "/" + str(io_write))
            stats = {"CONTAINER": container.name,
                     "CPU %": cpu_percent,
                     "MEM USAGE(MiB)": mem_usage,
                     "MEM LIMIT(MiB)": mem_limit,
                     "MEM %": mem_percent,
                     "BLOCK I/O(B)": block_io,
                     "NET I/O(B)": str(net_rxb) + "/" + str(net_txb)}
            return stats

    @check_container_id
    @wrap_docker_error
    def commit(self, context, container, repository=None, tag=None,
               message=None, author=None, changes=None, pause=None):
        with docker_utils.docker_client() as docker:
            repository = str(repository)
            # The pause is the caller's step: the compute manager pauses
            # the container itself when it was asked to (pause True) and
            # does not when it was not (False). docker is told not to
            # pause whenever the caller said which; with nothing said the
            # call is what it always was.
            options = {}
            if message:
                options['message'] = message
            if author:
                options['author'] = author
            if changes:
                options['changes'] = list(changes)
            if options or pause is not None:
                options['pause'] = False
            if tag is None or tag == "None":
                return docker.commit(container.container_id, repository,
                                     **options)
            else:
                tag = str(tag)
                return docker.commit(container.container_id, repository, tag,
                                     **options)

    def _encode_utf8(self, value):
        return value.encode('utf-8')

    def get_container_name(self, container):
        return consts.NAME_PREFIX + container.uuid

    def get_host_info(self):
        with docker_utils.docker_client() as docker:
            info = docker.info()
            total = info['Containers']
            paused = info['ContainersPaused']
            running = info['ContainersRunning']
            stopped = info['ContainersStopped']
            cpus = info['NCPU']
            architecture = info['Architecture']
            os_type = info['OSType']
            os = info['OperatingSystem']
            kernel_version = info['KernelVersion']
            labels = {}
            slabels = info['Labels']
            if slabels:
                for slabel in slabels:
                    kv = slabel.split("=")
                    label = {kv[0]: kv[1]}
                    labels.update(label)
            runtimes = []
            if 'Runtimes' in info:
                for key in info['Runtimes']:
                    runtimes.append(key)
            else:
                runtimes = ['runc']
            docker_root_dir = info['DockerRootDir']

            return {'total_containers': total,
                    'running_containers': running,
                    'paused_containers': paused,
                    'stopped_containers': stopped,
                    'cpus': cpus,
                    'architecture': architecture,
                    'os_type': os_type,
                    'os': os,
                    'kernel_version': kernel_version,
                    'labels': labels,
                    'runtimes': runtimes,
                    'docker_root_dir': docker_root_dir}

    def get_total_disk_for_container(self):
        try:
            disk_usage = psutil.disk_usage(self.docker_root_dir)
        except OSError as e:
            if e.errno != errno.ENOENT:
                raise
            LOG.warning('Docker data root doesnot exist.')
            # give another try with system root
            disk_usage = psutil.disk_usage('/')
        total_disk = disk_usage.total / 1024 ** 3
        # TODO(hongbin): deprecate reserve_disk_for_image in flavor of
        # reserved_host_disk_mb
        return (int(total_disk),
                int(total_disk * CONF.compute.reserve_disk_for_image))

    def add_security_group(self, context, container, security_group):

        with docker_utils.docker_client() as docker:
            network_driver = zun_network.driver(context=context,
                                                docker_api=docker)
            network_driver.add_security_groups_to_ports(container,
                                                        [security_group])

    def remove_security_group(self, context, container, security_group):

        with docker_utils.docker_client() as docker:
            network_driver = zun_network.driver(context=context,
                                                docker_api=docker)
            network_driver.remove_security_groups_from_ports(container,
                                                             [security_group])

    def get_available_nodes(self):
        return [self._host.get_hostname()]

    def get_available_resources(self):
        data = super(DockerDriver, self).get_available_resources()

        info = self.get_host_info()
        data['total_containers'] = info['total_containers']
        data['running_containers'] = info['running_containers']
        data['paused_containers'] = info['paused_containers']
        data['stopped_containers'] = info['stopped_containers']
        data['cpus'] = info['cpus']
        data['architecture'] = info['architecture']
        data['os_type'] = info['os_type']
        data['os'] = info['os']
        data['kernel_version'] = info['kernel_version']
        data['labels'] = info['labels']
        data['runtimes'] = info['runtimes']

        return data

    def capsule_runtimes(self):
        # A capsule this driver creates is created by dockerd, so it has the
        # runtimes every other container here has.
        return self.get_host_info()['runtimes']

    @wrap_docker_error
    def attach_volume(self, context, volume_mapping, container=None):
        if (volume_mapping.volume_provider == 'nfs' and
                getattr(container, 'container_type', None) ==
                consts.TYPE_CONTAINER):
            # The scheduler keeps such a container from a host like this
            # (ShareVolumeFilter). Said here as well, for one that was
            # sent to a host by name.
            raise exception.VolumeNotPrepared(_(
                'A share is mounted by the virtual machine of its '
                'container, which the containers of this host do not have '
                'under this driver'))
        super(DockerDriver, self).attach_volume(context, volume_mapping,
                                                container=container)

    def _refuse_hotplug_on_a_vm(self, container, verb):
        """Refuse to change a running sandbox's interfaces, and say why.

        Under a VM runtime the container's interfaces are the guest's,
        fixed when the sandbox booted. docker adds or removes the veth
        in the netns on the host and reports success, but nothing
        crosses into the guest: measured on kata, the container keeps
        exactly the interfaces and addresses it had, while the API and
        `inspect` both say the network is attached. A tenant told that
        their container joined a network it cannot reach is worse off
        than one who was refused.

        Stopped, the same request works -- the address is applied when
        the sandbox next boots -- so the refusal names that.
        """
        if container.status != consts.RUNNING:
            return
        runtime = self._runtime_of(container)
        if runtime == 'runc':
            return
        raise exception.Invalid(_(
            "Cannot %(verb)s a network on container %(container)s while it "
            "is running: it runs under the %(runtime)s runtime, whose "
            "interfaces are fixed when its sandbox boots. Stop the "
            "container, %(verb)s the network, and start it again.")
            % {'verb': verb, 'container': container.uuid,
               'runtime': runtime})

    def network_detach(self, context, container, network):
        self._refuse_hotplug_on_a_vm(container, 'detach')
        with docker_utils.docker_client() as docker:
            network_driver = zun_network.driver(context,
                                                docker_api=docker)
            network_driver.disconnect_container_from_network(container,
                                                             network)

            # Only clear network info related to this network
            # Cannot del container.address directly which will not update
            # changed fields of the container objects as the del operate on
            # the addresses object, only base.getter will called.
            update = container.addresses
            del update[network]
            container.addresses = update
            container.save(context)

    def network_attach(self, context, container, requested_network):
        self._refuse_hotplug_on_a_vm(container, 'attach')
        with docker_utils.docker_client() as docker:
            security_group_ids = None
            if container.security_groups:
                security_group_ids = utils.get_security_group_ids(
                    context, container.security_groups,
                    project_id=container.project_id)
            network_driver = zun_network.driver(context, docker_api=docker)
            network = requested_network['network']
            if network in container.addresses:
                raise exception.ZunException('Container %(container)s has '
                                             'already connected to the '
                                             'network %(network)s.'
                                             % {'container': container.uuid,
                                                'network': network})
            network_driver.get_or_create_network(context, network)
            addrs = network_driver.connect_container_to_network(
                container, requested_network,
                security_groups=security_group_ids)
            if addrs is None:
                raise exception.ZunException(_(
                    'Unexpected missing of addresses'))
            update = {}
            update[network] = addrs
            addresses = container.addresses
            addresses.update(update)
            container.addresses = addresses
            container.save(context)

    def create_network(self, context, neutron_net_id):
        with docker_utils.docker_client() as docker:
            network_driver = zun_network.driver(context, docker_api=docker)
            return network_driver.create_network(neutron_net_id)

    def delete_network(self, context, network):
        with docker_utils.docker_client() as docker:
            network_driver = zun_network.driver(context,
                                                docker_api=docker)
            network_driver.remove_network(network)

    def create_capsule(self, context, capsule, image, requested_networks,
                       requested_volumes):
        capsule = self.create(context, capsule, image, requested_networks,
                              requested_volumes)
        self.start(context, capsule)
        for container in capsule.init_containers:
            self._create_container_in_capsule(context, capsule, container,
                                              requested_networks,
                                              requested_volumes)
            self._wait_for_init_container(context, container)
            container.save(context)
        for container in capsule.containers:
            self._create_container_in_capsule(context, capsule, container,
                                              requested_networks,
                                              requested_volumes)
        return capsule

    def _create_container_in_capsule(self, context, capsule, container,
                                     requested_networks, requested_volumes):
        # pull image
        image_driver_name = container.image_driver
        repo, tag = utils.parse_image_name(container.image, image_driver_name)
        image_pull_policy = utils.get_image_pull_policy(
            container.image_pull_policy, tag)
        image, image_loaded = self.pull_image(
            context, repo, tag, image_pull_policy, image_driver_name)
        image['repo'], image['tag'] = repo, tag
        if not image_loaded:
            self.load_image(image['path'])
        if image_driver_name == 'glance':
            self.read_tar_image(image)
        if image['tag'] != tag:
            LOG.warning("The input tag is different from the tag in tar")

        # create container
        with docker_utils.docker_client() as docker:
            name = container.name
            LOG.debug('Creating container with image %(image)s name %(name)s',
                      {'image': image['image'], 'name': name})
            volmaps = requested_volumes.get(container.uuid, [])
            binds = self._get_binds(context, volmaps)
            kwargs = {
                'name': self.get_container_name(container),
                'command': container.command,
                'environment': container.environment,
                'working_dir': container.workdir,
                'labels': container.labels,
                'tty': container.tty,
                'stdin_open': container.interactive,
                'entrypoint': container.entrypoint,
            }
            # Same as the other create path: an unset field leaves the
            # image's USER in charge, and '' would not.
            if container.user:
                kwargs['user'] = container.user

            host_config = {}
            host_config['privileged'] = container.privileged
            self._apply_security_context(container, kwargs, host_config)
            host_config['binds'] = binds
            host_config['network_mode'] = 'container:%s' % capsule.container_id
            # TODO(hongbin): Uncomment this after docker-py add support for
            # container mode for pid namespace.
            # host_config['pid_mode'] = 'container:%s' % capsule.container_id
            host_config['ipc_mode'] = 'container:%s' % capsule.container_id
            if container.auto_remove:
                host_config['auto_remove'] = container.auto_remove
            if container.memory is not None:
                host_config['mem_limit'] = str(container.memory) + 'M'
            if container.cpu is not None:
                host_config.update(_cpu_limits(container.cpu))
            if container.restart_policy:
                count = int(container.restart_policy['MaximumRetryCount'])
                name = container.restart_policy['Name']
                host_config['restart_policy'] = {'Name': name,
                                                 'MaximumRetryCount': count}

            if container.disk:
                disk_size = str(container.disk) + 'G'
                host_config['storage_opt'] = {'size': disk_size}
            # The time unit in docker of heath checking is us, and the unit
            # of interval and timeout is seconds.
            healthcheck = _healthcheck(container)
            if healthcheck:
                kwargs['healthcheck'] = healthcheck
            self._apply_create_options(container, host_config)

            kwargs['host_config'] = docker.create_host_config(**host_config)
            image_repo = utils.image_reference(image['repo'], image['tag'])
            response = docker.create_container(image_repo, **kwargs)
            container.container_id = response['Id']
            with _time_to_start(docker):
                docker.start(container.container_id)

            response = docker.inspect_container(container.container_id)
            self._populate_container(container, response, force=True)
            container.save(context)

    def _wait_for_init_container(self, context, container, timeout=3600):
        def retry_if_result_is_false(result):
            return result is False

        def check_init_container_stopped():
            status = self.show(context, container).status
            if status == consts.STOPPED:
                return True
            elif status == consts.RUNNING:
                return False
            else:
                raise exception.ZunException(
                    _("Container has unexpected status: %s") % status)

        r = tenacity.Retrying(
            stop=tenacity.stop_after_delay(timeout),
            wait=tenacity.wait_exponential(),
            retry=tenacity.retry_if_result(retry_if_result_is_false))
        # Not r.call(): deprecated in tenacity 7 and removed in 8. Not
        # r(...) either: Retrying is only callable since 7, and 6 is still
        # allowed. wraps() works across all of them.
        r.wraps(check_init_container_stopped)()

    def delete_capsule(self, context, capsule, force):
        merged_containers = (
            list(capsule.containers)
            + list(capsule.init_containers)
        )
        for container in merged_containers:
            self._delete_container_in_capsule(context, capsule, container,
                                              force)
        with docker_utils.docker_client() as docker:
            try:
                docker.stop(capsule.container_id)
            except errors.APIError as api_error:
                if is_not_found(api_error):
                    pass
        self.delete(context, capsule, force)

    def _delete_container_in_capsule(self, context, capsule, container, force):
        if not container.container_id:
            return

        with docker_utils.docker_client() as docker:
            try:
                docker.stop(container.container_id)
                docker.remove_container(container.container_id,
                                        force=force)
            except errors.APIError as api_error:
                if is_not_found(api_error):
                    return
                if is_not_connected(api_error):
                    return
                raise
