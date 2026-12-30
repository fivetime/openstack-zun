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

import copy
import datetime
import os
import platform
import re
import sys

import os_resource_classes as orc
from oslo_log import log as logging
from oslo_utils import importutils
from oslo_utils import units
import psutil
from stevedore import driver as stevedore_driver

from zun.common import exception
from zun.common.i18n import _
from zun.common import utils
import zun.conf
from zun.container.os_capability.linux import os_capability_linux
from zun import objects
from zun.volume import driver as vol_driver


LOG = logging.getLogger(__name__)
CONF = zun.conf.CONF

_RFC3339 = re.compile(
    r'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$')


# TODO(hongbin): define a list of standard traits keyed by capabilities
CAPABILITY_TRAITS_MAP = {}

# Placement's standard architecture traits, keyed by the normalised machine
# name. A host whose architecture is not listed reports no trait at all, which
# leaves it schedulable only by requests that ask for no architecture.
ARCH_TRAITS = {
    'x86_64': 'COMPUTE_ARCH_X86_64',
    'aarch64': 'COMPUTE_ARCH_AARCH64',
    'ppc64le': 'COMPUTE_ARCH_PPC64LE',
    's390x': 'COMPUTE_ARCH_S390X',
    'riscv64': 'COMPUTE_ARCH_RISCV64',
}

# Spellings that mean the same machine, so a caller writing arm64 (the
# Kubernetes spelling) and one writing aarch64 (the Linux one) reach the same
# host. Shared with the API layer so both ends normalise identically.
ARCH_ALIASES = {
    'amd64': 'x86_64',
    'x86-64': 'x86_64',
    'arm64': 'aarch64',
}


def reading_time(stamp):
    """When a runtime took a reading, as ISO 8601 UTC, or None.

    The runtimes say it differently -- docker as RFC 3339 with nanoseconds
    and the zero time when it has no reading, the CRI as nanoseconds since
    the epoch and zero when it has none -- and a caller computing a rate,
    or recording a sample, must not have to know which runtime answered.
    So every driver hands its reading time through here and the rest of
    zun sees one form. Microseconds are all a consumer keeps.
    """
    if isinstance(stamp, bool) or stamp is None:
        return None
    if isinstance(stamp, int):
        if stamp <= 0:
            return None
        seconds, nanos = divmod(stamp, 10 ** 9)
        moment = datetime.datetime.fromtimestamp(
            seconds, datetime.timezone.utc).replace(microsecond=nanos // 1000)
        return moment.isoformat()
    match = _RFC3339.match(str(stamp))
    if not match or match.group(1).startswith('0001-01-01'):
        return None
    head, frac, zone = match.groups()
    try:
        moment = datetime.datetime.strptime(head, '%Y-%m-%dT%H:%M:%S')
    except ValueError:
        return None
    moment = moment.replace(microsecond=int(((frac or '') + '000000')[:6]))
    if zone and zone != 'Z':
        sign = 1 if zone[0] == '+' else -1
        digits = zone[1:].replace(':', '')
        moment -= sign * datetime.timedelta(hours=int(digits[:2]),
                                            minutes=int(digits[2:]))
    return moment.replace(tzinfo=datetime.timezone.utc).isoformat()


def host_architecture():
    """Return this host's architecture under its canonical name."""
    machine = platform.machine().lower()
    return ARCH_ALIASES.get(machine, machine)


def load_container_driver(container_driver=None):
    """Load a container driver module.

    Load the container driver module specified by the container_driver
    configuration option or, if supplied, the driver name supplied as an
    argument.
    :param container_driver: a container driver name to override the config opt
    :returns: a ContainerDriver instance
    """
    if not container_driver:
        container_driver = CONF.container_driver
        if not container_driver:
            LOG.error("Container driver option required, "
                      "but not specified")
            sys.exit(1)

    LOG.info("Loading container driver '%s'", container_driver)
    try:
        if container_driver.startswith('docker.driver.'):
            # case 1: (deprecated) CONF.container_driver is
            # 'docker.driver.DockerDriver'
            container_driver = 'zun.container.%s' % container_driver
            driver = importutils.import_object(container_driver)
        elif container_driver.startswith('zun.'):
            # case 2: (deprecated) CONF.container_driver is
            # 'zun.container.docker.driver.DockerDriver'
            driver = importutils.import_object(container_driver)
        else:
            # case 3: CONF.container_driver is (for example) 'docker'
            # load from entry point in this case.
            driver = stevedore_driver.DriverManager(
                "zun.container.driver",
                container_driver,
                invoke_on_load=True).driver

        if not isinstance(driver, ContainerDriver):
            if not isinstance(driver, BaseDriver):
                raise Exception(_('Expected driver of type: %s') %
                                str(ContainerDriver))
            # Capsule-only host: the driver still reports resources through
            # BaseDriver, but it does not serve the Container API.
            LOG.warning("Container driver '%s' does not implement the "
                        "Container API; this host serves capsules only.",
                        container_driver)

        return driver
    except ImportError:
        LOG.exception("Unable to load the container driver")
        sys.exit(1)


def load_capsule_driver():
    driver = stevedore_driver.DriverManager(
        "zun.capsule.driver",
        CONF.capsule_driver,
        invoke_on_load=True).driver

    if not isinstance(driver, CapsuleDriver):
        raise Exception(_('Expected driver of type: %s') %
                        str(ContainerDriver))

    return driver


class BaseDriver(object):
    """Base class for driver."""

    # Whether this driver pulls an image itself while creating a container.
    # ⚠️ This used to be probed with hasattr(driver, 'pull_image'), which
    # conflated "has the method" with "wants the caller to pre-pull". The CRI
    # driver later grew pull_image to serve the images API, and the probe
    # flipped on its own: every capsule began pre-pulling its own sandbox
    # image, which is not a real image, and no new capsule could start while
    # every running one carried on. A capability the caller depends on has to
    # be stated, not inferred from the shape of the class.
    pulls_own_images = False

    def __init__(self):
        self.volume_drivers = {}
        for driver_name in CONF.volume.driver_list:
            driver = vol_driver.driver(driver_name)
            self.volume_drivers[driver_name] = driver
        self.cpu_allocation_ratio = CONF.compute.cpu_allocation_ratio
        self.ram_allocation_ratio = CONF.compute.ram_allocation_ratio

    def get_host_numa_topology(self):
        numa_topo_obj = objects.NUMATopology()
        os_capability_linux.LinuxHost().get_host_numa_topology(numa_topo_obj)
        return numa_topo_obj

    def get_pci_resources(self):
        return os_capability_linux.LinuxHost().get_pci_resources()

    def get_host_mem(self):
        return os_capability_linux.LinuxHost().get_host_mem()

    def get_total_disk_for_container(self):
        # The filesystem tenants fill, which is not always the system's.
        path = CONF.volume.empty_dir_image_dir
        disk_usage = psutil.disk_usage(
            path if path and os.path.isdir(path) else '/')
        total_disk = disk_usage.total / 1024 ** 3
        # TODO(hongbin): deprecate reserve_disk_for_image in flavor of
        # reserved_host_disk_mb
        return (int(total_disk),
                int(total_disk * CONF.compute.reserve_disk_for_image))

    def _get_volume_driver(self, volume_mapping):
        driver_name = volume_mapping.volume_provider
        driver = self.volume_drivers.get(driver_name)
        if not driver:
            msg = _("The volume provider '%s' is not supported") % driver_name
            raise exception.VolumeNotPrepared(msg)

        return driver

    def attach_volume(self, context, volume_mapping, container=None):
        volume_driver = self._get_volume_driver(volume_mapping)
        if container is not None and self.uses_block_passthrough(
                container, volume_mapping):
            volume_driver.attach(context, volume_mapping,
                                 block_passthrough=True)
        else:
            volume_driver.attach(context, volume_mapping)

    #: Whether a volume attached at the start can be detached once its
    #: container has stopped (see zun.volume.at_start). Not where the
    #: machine a stopped container ran in goes on running with the volume
    #: plugged into it.
    releases_volumes_of_stopped = False

    #: Whether the machine a container ran in goes on running once the
    #: container has stopped. It is then put away (part_from_volumes)
    #: whether or not there is a volume to take out of it: it holds
    #: memory of the node, and answers at the container's address.
    machine_outlives_container = False

    def part_from_volumes(self, context, container):
        """Take a stopped container's volumes out of whatever still has them.

        Before they are let go. Nothing has them once the container has
        stopped, unless a driver says otherwise.
        """

    def uses_block_passthrough(self, container, volume_mapping):
        """Whether this volume goes to this container as a block device.

        Only a driver that can hand a device to a VM says yes.
        """
        return False

    def detach_volume(self, context, volume_mapping):
        volume_driver = self._get_volume_driver(volume_mapping)
        volume_driver.detach(context, volume_mapping)

    def forget_volume(self, context, volume_mapping):
        """Drop a volume that was to be attached at a start that never was."""
        self._get_volume_driver(volume_mapping).forget(context,
                                                       volume_mapping)

    def extend_volume(self, context, volume_mapping, requested_gib,
                      sandbox_id=None):
        """Grow an attached volume in place.

        Not every volume kind can be: a share is grown by the file server and
        never touched here, and an emptyDir has no size to grow. The driver
        that can says so by implementing it. `sandbox_id` names the VM a
        volume may have been given to, which then has to be told.
        """
        volume_driver = self._get_volume_driver(volume_mapping)
        extend = getattr(volume_driver, 'extend', None)
        if extend is None:
            raise exception.ZunException(_(
                'volumes of type %s cannot be extended in place')
                % volume_mapping.volume_provider)
        extend(context, volume_mapping, requested_gib,
               sandbox_id=sandbox_id)

    def update_file_volume(self, context, volume_mapping, contents):
        volume_driver = self._get_volume_driver(volume_mapping)
        volume_driver.update_file(context, volume_mapping, contents)

    def delete_volume(self, context, volume_mapping):
        volume_driver = self._get_volume_driver(volume_mapping)
        volume_driver.delete(context, volume_mapping)

    def is_volume_available(self, context, volume_mapping):
        volume_driver = self._get_volume_driver(volume_mapping)
        return volume_driver.is_volume_available(context, volume_mapping)

    def is_volume_deleted(self, context, volume_mapping):
        volume_driver = self._get_volume_driver(volume_mapping)
        return volume_driver.is_volume_deleted(context, volume_mapping)

    def get_available_nodes(self):
        return [CONF.host]

    def node_support_disk_quota(self, container=None):
        return False

    def unenforceable_limits(self, container):
        """The limits this node was asked for and cannot apply.

        Returns a list of (field, docker option) pairs. A driver that can
        apply everything it is given returns nothing, which is the default:
        the alternative -- a limit accepted and never applied -- is a
        container that believes it is bounded and is not, and for a limit
        whose whole job is to bound a fault (a fork bomb, a noisy disk)
        that belief is the dangerous part.
        """
        return []

    def get_host_default_base_size(self):
        return None

    def get_available_resources(self):
        """Retrieve resource information.

        This method is called when zun-compute launches, and
        as part of a periodic task that records the results in the DB.

        :returns: dictionary containing resource info
        """
        data = {}

        numa_topo_obj = self.get_host_numa_topology()
        data['numa_topology'] = numa_topo_obj
        meminfo = self.get_host_mem()
        (mem_total, mem_free, mem_ava, mem_used) = meminfo
        data['mem_total'] = mem_total // units.Ki
        data['mem_free'] = mem_free // units.Ki
        data['mem_available'] = mem_ava // units.Ki
        data['mem_used'] = mem_used // units.Ki
        disk_total, disk_reserved = self.get_total_disk_for_container()
        data['disk_total'] = disk_total - disk_reserved
        disk_quota_supported = self.node_support_disk_quota()
        data['disk_quota_supported'] = disk_quota_supported
        data['enable_cpu_pinning'] = CONF.compute.enable_cpu_pinning
        # Reported here rather than left to each driver: without them a
        # capsule-only host shows zero CPUs and no architecture at all, which
        # misleads anyone reading `zun host show` and leaves a mixed-platform
        # deployment with nothing to place workloads by.
        data['cpus'] = psutil.cpu_count() or 0
        data['architecture'] = host_architecture()

        return data

    def node_is_available(self, nodename):
        """Return whether this compute service manages a particular node."""
        if nodename in self.get_available_nodes():
            return True
        return False

    def update_provider_tree(self, provider_tree, nodename):
        """Update a ProviderTree object with current resource provider,
        inventory information.
        :param zun.compute.provider_tree.ProviderTree provider_tree:
            A zun.compute.provider_tree.ProviderTree object representing all
            the providers in the tree associated with the compute node, and any
            sharing providers (those with the ``MISC_SHARES_VIA_AGGREGATE``
            trait) associated via aggregate with any of those providers (but
            not *their* tree- or aggregate-associated providers), as currently
            known by placement.
        :param nodename:
            String name of the compute node (i.e. ComputeNode.hostname)
            for which the caller is requesting updated provider information.
        """
        def _get_local_gb_info():
            return self.get_total_disk_for_container()[0]

        def _get_memory_mb_total():
            mem_total, mem_free, mem_ava, mem_used = self.get_host_mem()
            return mem_total // units.Ki

        def _get_vcpu_total():
            return psutil.cpu_count()

        disk_gb = _get_local_gb_info()
        memory_mb = _get_memory_mb_total()
        vcpus = _get_vcpu_total()

        # NOTE(yikun): If the inv record does not exists, the allocation_ratio
        # will use the CONF.xxx_allocation_ratio value if xxx_allocation_ratio
        # is set, and fallback to use the initial_xxx_allocation_ratio
        # otherwise.
        inv = provider_tree.data(nodename).inventory
        ratios = self._get_allocation_ratios(inv)
        self.cpu_allocation_ratio = ratios[orc.VCPU]
        self.ram_allocation_ratio = ratios[orc.MEMORY_MB]
        result = {
            orc.VCPU: {
                'total': vcpus,
                'min_unit': 1,
                'max_unit': vcpus,
                'step_size': 1,
                'allocation_ratio': ratios[orc.VCPU],
                # TODO(hongbin): handle the case that the zun's reserved value
                # override the nova's one
                'reserved': CONF.compute.reserved_host_cpus,
            },
            orc.MEMORY_MB: {
                'total': memory_mb,
                'min_unit': 1,
                'max_unit': memory_mb,
                'step_size': 1,
                'allocation_ratio': ratios[orc.MEMORY_MB],
                # TODO(hongbin): handle the case that the zun's reserved value
                # override the nova's one
                'reserved': CONF.compute.reserved_host_memory_mb,
            },
        }

        # If a sharing DISK_GB provider exists in the provider tree, then our
        # storage is shared, and we should not report the DISK_GB inventory in
        # the compute node provider.
        # TODO(efried): Reinstate non-reporting of shared resource by the
        # compute RP once the issues from bug #1784020 have been resolved.
        if provider_tree.has_sharing_provider(orc.DISK_GB):
            LOG.debug('Ignoring sharing provider - see bug #1784020')
        result[orc.DISK_GB] = {
            'total': disk_gb,
            'min_unit': 1,
            'max_unit': disk_gb,
            'step_size': 1,
            'allocation_ratio': ratios[orc.DISK_GB],
            # TODO(hongbin): handle the case that the zun's reserved value
            # override the nova's one
            'reserved': self._get_reserved_host_disk_gb_from_config(),
        }

        provider_tree.update_inventory(nodename, result)

        # Now that we updated the ProviderTree, we want to store it locally
        # so that spawn() or other methods can access it thru a getter
        self.provider_tree = copy.deepcopy(provider_tree)

    def get_cpu_allocation_ratio(self):
        return self.cpu_allocation_ratio

    def get_ram_allocation_ratio(self):
        return self.ram_allocation_ratio

    @staticmethod
    def _get_allocation_ratios(inventory):
        """Get the cpu/ram/disk allocation ratios for the given inventory.

        This utility method is used to get the inventory allocation ratio
        for VCPU, MEMORY_MB and DISK_GB resource classes based on the following
        precedence:

        * Use ``[DEFAULT]/*_allocation_ratio`` if set - this overrides
          everything including externally set allocation ratios on the
          inventory via the placement API
        * Use ``[DEFAULT]/initial_*_allocation_ratio`` if a value does not
          exist for a given resource class in the ``inventory`` dict
        * Use what is already in the ``inventory`` dict for the allocation
          ratio if the above conditions are false

        :param inventory: dict, keyed by resource class, of inventory
                          information.
        :returns: Return a dict, keyed by resource class, of allocation ratio
        """
        keys = {'cpu': orc.VCPU,
                'ram': orc.MEMORY_MB,
                'disk': orc.DISK_GB}
        result = {}
        for res, rc in keys.items():
            attr = '%s_allocation_ratio' % res
            conf_ratio = getattr(CONF.compute, attr)
            if conf_ratio:
                result[rc] = conf_ratio
            elif rc not in inventory:
                result[rc] = getattr(CONF.compute, 'initial_%s' % attr)
            else:
                result[rc] = inventory[rc]['allocation_ratio']
        return result

    @staticmethod
    def _get_reserved_host_disk_gb_from_config():
        return utils.convert_mb_to_ceil_gb(CONF.compute.reserved_host_disk_mb)

    def capabilities_as_traits(self):
        """Returns this driver's capabilities dict where the keys are traits

        Traits can only be standard compute capabilities traits from
        the os-traits library.

        :returns: dict, keyed by trait, of this driver's capabilities where the
            values are booleans indicating if the driver supports the trait

        """
        traits = {}
        # The architecture trait is what lets Placement refuse a host that
        # cannot run the image at all. Without it a request for one platform
        # is happily scheduled onto another, and the failure only surfaces when
        # the container tries to execute.
        arch_trait = ARCH_TRAITS.get(host_architecture())
        if arch_trait:
            traits[arch_trait] = True
        for capability, supported in self.capabilities.items():
            if capability in CAPABILITY_TRAITS_MAP:
                traits[CAPABILITY_TRAITS_MAP[capability]] = supported

        return traits


#: What a figure nobody measured looks like. Spelled the way docker's own
#: client spells one (cli/command/container/formatter_stats.go), because a
#: zero here reads as an idle disk -- a claim nobody made.
NO_VALUE_PAIR = '-- / --'


def cpu_percent(total_ns, previous_total_ns, system_ns, previous_system_ns,
                online_cpus):
    """What share of the machine a container used between two samples.

    A ratio of two counters is not a percentage: both have been climbing
    since boot, so `total / system` answers "what fraction of all CPU time
    ever spent went to this container", which tends to zero on a host that
    has been up a while and says nothing about now. What a reader means by
    "CPU %" is the share used *between two readings*, which is the change
    in the container's time over the change in the machine's, times the
    number of CPUs that time was spread over.

    The scale is docker's: 100% is one CPU fully used, so a container
    with four busy cores reads 400%. Both drivers have to agree on this or
    the same key means different things -- and they did not: one answered
    on this scale and the other as a share of the whole machine, which on
    a 32-core host is the same load reported thirty-two times smaller.

    Returns 0.0 when there is nothing to compare against -- a first
    reading, or two readings with no time between them -- because a share
    of no elapsed time is not a number.
    """
    delta_total = (total_ns or 0) - (previous_total_ns or 0)
    delta_system = (system_ns or 0) - (previous_system_ns or 0)
    if delta_total <= 0 or delta_system <= 0:
        return 0.0
    return (delta_total / delta_system) * (online_cpus or 1) * 100.0


def cpu_percent_over_time(cpu_ns, previous_cpu_ns, elapsed_ns):
    """The same figure from a CPU counter and a wall clock.

    A runtime that reports CPU time and a timestamp, rather than the
    machine's total CPU time, arrives at the same answer this way: CPU
    nanoseconds spent per nanosecond elapsed is the number of CPUs kept
    busy, and docker calls one busy CPU 100%.
    """
    burned = (cpu_ns or 0) - (previous_cpu_ns or 0)
    if burned <= 0 or not elapsed_ns or elapsed_ns <= 0:
        return 0.0
    return (burned / elapsed_ns) * 100.0


def process_table(text):
    """`ps` output in the shape the api-ref documents for top.

    The last column is the command and holds spaces, so a row is split
    into exactly as many fields as there are headings and the remainder
    stays with the last one.
    """
    lines = [line for line in (text or '').splitlines() if line.strip()]
    if not lines:
        return {'Titles': [], 'Processes': []}
    titles = lines[0].split()
    return {'Titles': titles,
            'Processes': [line.split(None, len(titles) - 1)
                          for line in lines[1:]]}


def security_context_of(container):
    """The securityContext this container was created with, or {}.

    Carried in the healthcheck column beside the probes, which is where the
    API puts it (capsules.py) -- the same column, for the same reason: a new
    one means a migration. Read here so both drivers see the same request;
    until they did, a pod's securityContext reached only the CRI driver and a
    docker host ran it as root with a writable root filesystem, silently.
    """
    return (container.healthcheck or {}).get('k8s_security_context') or {}


class ContainerDriver(object):
    """Interface for container driver."""

    def create(self, context, container, **kwargs):
        """Create a container."""
        raise NotImplementedError()

    def commit(self, context, container, repository, tag):
        """Commit a container."""
        raise NotImplementedError()

    def delete(self, context, container, force):
        """Delete a container."""
        raise NotImplementedError()

    def list(self, context):
        """List all containers."""
        raise NotImplementedError()

    def owners_held(self):
        """The uuids this driver's runtime holds anything for, by its mark.

        Whatever the records say of them. Raises when the runtime cannot
        be asked.
        """
        return []

    def reap_orphans(self, context, min_age, dry_run=False):
        """Remove runtime objects this driver's authority no longer claims.

        Optional: a driver that cannot name an authority should not guess.
        Returns (reaped, skipped_young, failed).
        """
        return (0, 0, 0)

    def list_local_images(self):
        """Images the runtime holds, as {'id', 'tags', 'size', 'pinned'}.

        What this runtime has on this node, not what any catalogue says
        exists. A driver that cannot answer returns nothing and its node
        simply never reclaims, which is the safe direction.
        """
        return []

    def local_image_id(self, ref):
        """The id this node's runtime has an image by, or None without it."""
        return None

    def image_disk_path(self):
        """A path on the file system this runtime keeps its images on.

        None where that is not known: nothing then looks at its free space.
        """
        return None

    def images_in_use(self):
        """Image ids some container on this node still needs, as a set.

        Asked of the runtime rather than of Zun's own records, so that a
        container belonging to something else sharing this runtime keeps
        its image too. Stopped containers count: an image is what they
        would start from.
        """
        return set()

    def remove_local_image(self, image_id):
        """Remove one image from this node's runtime.

        Only the local copy. Nothing is removed from a registry, and a
        removed image is pulled again the next time it is wanted.
        """
        raise NotImplementedError()

    def sample_capsules(self, context, capsules):
        """One reading per capsule as a whole, by uuid.

        The capsule's own account -- its sandbox -- rather than a sum of
        its containers: a sandbox holds more than its containers do (the
        pause process, the network namespace), and its figures are what a
        capsule as one billable thing used. Taken when asked; a capsule
        the runtime will not answer about is absent, never zeroed.
        """
        return {}

    def sample_counters(self, context, containers):
        """One cheap reading per container, for the whole host at once.

        Called when someone asks, never on a schedule: it takes a single
        sample and does not wait for a second one, because the caller
        compares its own consecutive readings rather than asking the
        runtime to do it. That is the difference between five
        milliseconds a container and two seconds a container.

        Answers {uuid: counters} in the shape raw_stats uses, minus the
        previous sample -- there is none in a single reading. The reading
        time goes through reading_time(), so every driver answers in the
        same form. A container that cannot be sampled is absent rather
        than zeroed.
        """
        return {}

    def measure_writable_layers(self, context, containers):
        """Bytes each container has written over its image, by uuid.

        Only what the container itself put there: the image layers are
        shared and read-only and are accounted for wherever the image
        lives, so counting them here would charge a tenant twice for the
        same bytes. A container the driver cannot measure is simply absent
        from the answer, which the reader shows as unknown rather than as
        zero -- zero would say it occupies nothing.

        Measured only when a caller asks (``size=true``): walking a
        writable layer reads the disk, and nothing should pay for that
        unless someone wants the figure.
        """
        return {}

    def update_containers_states(self, context, containers, manager):
        """Update containers states."""
        raise NotImplementedError()

    def show(self, context, container):
        """Show the details of a container."""
        raise NotImplementedError()

    def reboot(self, context, container):
        """Reboot a container."""
        raise NotImplementedError()

    def stop(self, context, container):
        """Stop a container."""
        raise NotImplementedError()

    def start(self, context, container):
        """Start a container."""
        raise NotImplementedError()

    def pause(self, context, container):
        """Pause a container."""
        raise NotImplementedError()

    def unpause(self, context, container):
        """Unpause a container."""
        raise NotImplementedError()

    def show_logs(self, context, container, stdout=True, stderr=True,
                  timestamps=False, tail='all', since=None):
        """Show logs of a container."""
        raise NotImplementedError()

    def execute_create(self, context, container, command, **kwargs):
        """Create an execute instance for running a command."""
        raise NotImplementedError()

    def execute_run(self, exec_id, command, timeout=None):
        """Run the command specified by an execute instance.

        Waits `timeout` seconds for it, or the driver's configured limit
        when none is given.
        """
        raise NotImplementedError()

    def execute_resize(self, exec_id, height, width):
        """Resizes the tty session used by the exec."""
        raise NotImplementedError()

    def execute_create_stream(self, context, container, command, stdin,
                              **session):
        """Make, without starting, a command for zun-wsproxy to stream.

        Answers what the proxy needs to start it and read it, as a dict with
        'kind' (which of the proxy's ways of reaching a runtime), 'url'
        (where) and, when the runtime names its exec, 'exec_id'. No
        terminal: stdout and stderr stay apart.
        """
        raise exception.OperationNotSupported(message=_(
            'this container runtime cannot stream an exec'))

    def execute_kill(self, exec_id):
        """Kill a command started through exec, given up on by its caller."""
        raise NotImplementedError()

    def kill(self, context, container, signal):
        """Kill a container with specified signal."""
        raise NotImplementedError()

    def get_websocket_url(self, context, container):
        """Get websocket url of a container."""
        raise NotImplementedError()

    def get_logs_url(self, context, container, stdout=True, stderr=True):
        """Get the url of a session that follows a container's output.

        Like attach, but one way: nothing is sent to the process, so a
        container that was created without a terminal can still be followed.
        What it carries is output written from now on; what was written
        before it opened is what show_logs returns.
        """
        raise NotImplementedError()

    def resize(self, context, container, height, weight):
        """Resize tty of a container."""
        raise NotImplementedError()

    def resize_at_start(self, context, container, height, width):
        """Size the terminal of a container that is about to be started."""
        raise NotImplementedError()

    def top(self, context, container, ps_args):
        """Display the running processes inside the container."""
        raise NotImplementedError()

    def get_archive(self, context, container, path, stat_only=False):
        """Copy resource from a container."""
        raise NotImplementedError()

    def put_archive(self, context, container, path, data):
        """Copy resource to a container."""
        raise NotImplementedError()

    def stats(self, context, container):
        """Display stats of the container."""
        raise NotImplementedError()

    def update(self, context, container):
        """Update a container."""
        raise NotImplementedError()

    def add_security_group(self, context, container, security_group, **kwargs):
        raise NotImplementedError()

    def remove_security_group(self, context, container, security_group,
                              **kwargs):
        raise NotImplementedError()

    def reclaim_stale_networks(self, context):
        """Remove this node's wrappers for networks nothing here uses.

        Only a driver that makes a per-node object for a neutron network
        has anything to reclaim; the CRI driver plumbs a sandbox straight
        into neutron and has nothing of its own to leave behind.
        """
        return

    def network_detach(self, context, container, network):
        raise NotImplementedError()

    def network_attach(self, context, container, requested_network):
        raise NotImplementedError()

    def create_network(self, context, network):
        raise NotImplementedError()

    def delete_network(self, context, network):
        raise NotImplementedError()

    def pull_image(self, context, repo, tag, **kwargs):
        raise NotImplementedError()

    def search_image(self, context, repo, tag, driver_name, exact_match):
        raise NotImplementedError()

    def create_image(self, context, image_name, image_driver):
        raise NotImplementedError()

    def upload_image_data(self, context, image, image_tag, image_data,
                          image_driver):
        raise NotImplementedError()

    def delete_committed_image(self, context, img_id, image_driver):
        raise NotImplementedError()

    def delete_image(self, context, img_id, image_driver):
        raise NotImplementedError()


class CapsuleDriver(object):
    """Interface for container driver."""

    def abandon_create(self, capsule_uuid):
        """Ask a create of this capsule still in progress to give up.

        Called as a delete arrives, ahead of the lock the create holds.
        A driver whose create cannot be interrupted need do nothing: the
        delete then waits for the create, as it always has.
        """

    def forget_abandoned(self, capsule_uuid):
        """The delete abandon_create announced has finished."""

    def resume_capsule(self, context, capsule, on_done):
        """Pick up a capsule a zun-compute restart caught starting.

        Returns False when it cannot be, and the capsule has failed.
        """
        return False

    def capsule_runtimes(self):
        """The runtimes a capsule on this host can ask for.

        Reported apart from the container driver's runtimes because a capsule
        is not created by the container driver: on a docker host it goes to
        containerd's CRI, whose handlers are configured separately from
        dockerd's runtimes and need not match them by name or by number.

        Returns a list of names, or None when it cannot be told -- which the
        scheduler reads as "judge by the host's runtimes", the behaviour
        before the two were told apart, rather than as "offers none".
        """
        return None

    def create_capsule(self, context, capsule, **kwargs):
        raise NotImplementedError()

    def delete_capsule(self, context, capsule, **kwargs):
        raise NotImplementedError()
