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

import abc
import functools
import os
import shutil
import socket

from oslo_concurrency import lockutils
from oslo_log import log as logging
from oslo_serialization import jsonutils
from oslo_utils import excutils
from oslo_utils import fileutils
from oslo_utils import units
from stevedore import driver as stevedore_driver

from zun.common import exception
from zun.common.i18n import _
from zun.common import mount
from zun.common import utils
from zun.compute import reasons
from zun.volume import manila
import zun.conf
from zun.volume import at_start
from zun.volume import cinder_api
from zun.volume import cinder_workflow
from zun.volume import guest_volume
from zun.volume import passthrough
from zun.volume import storage_network
from zun.volume import storage_tls

LOG = logging.getLogger(__name__)

CONF = zun.conf.CONF


def driver(driver_name, *args, **kwargs):
    LOG.info("Loading volume driver '%s'", driver_name)
    volume_driver = stevedore_driver.DriverManager(
        "zun.volume.driver",
        driver_name,
        invoke_on_load=True,
        invoke_args=args,
        invoke_kwds=kwargs).driver
    if not isinstance(volume_driver, VolumeDriver):
        raise exception.ZunException(_("Invalid volume driver type"))
    return volume_driver


def validate_volume_provider(supported_providers):
    """Wraps a method to validate volume provider."""

    def decorator(function):
        @functools.wraps(function)
        def decorated_function(self, context, volume, *args, **kwargs):
            provider = volume.volume_provider
            if provider not in supported_providers:
                msg = _("The volume provider '%s' is not supported") % provider
                raise exception.VolumeNotPrepared(msg)

            return function(self, context, volume, *args, **kwargs)

        return decorated_function
    return decorator


class VolumeDriver(object, metaclass=abc.ABCMeta):
    """The base class that all Volume classes should inherit from."""

    def attach(self, *args, **kwargs):
        raise NotImplementedError()

    def detach(self, *args, **kwargs):
        raise NotImplementedError()

    def delete(self, *args, **kwargs):
        raise NotImplementedError()

    def bind_mount(self, *args, **kwargs):
        raise NotImplementedError()

    def is_volume_available(self, context, volmap):
        raise NotImplementedError()

    def is_volume_deleted(self, context, volmap):
        raise NotImplementedError()


def _apply_file_attributes(filename, volmap):
    """The contents file's mode and owner, as asked for (API 1.54).

    Set on the node's copy, which is what the container sees through the
    bind. Unset keeps what writing the file gave it.
    """
    mode = getattr(volmap, 'file_mode', None)
    uid = getattr(volmap, 'file_uid', None)
    gid = getattr(volmap, 'file_gid', None)
    uid = uid if isinstance(uid, int) else None
    gid = gid if isinstance(gid, int) else None
    if uid is not None or gid is not None:
        os.chown(filename,
                 uid if uid is not None else -1,
                 gid if gid is not None else -1)
    if isinstance(mode, int):
        os.chmod(filename, mode)


class Local(VolumeDriver):

    supported_providers = ['local']

    @validate_volume_provider(supported_providers)
    def attach(self, context, volmap):
        mountpoint = mount.get_mountpoint(volmap.volume.uuid)
        fileutils.ensure_tree(mountpoint)
        filename = '/'.join([mountpoint, volmap.volume.uuid])
        with open(filename, 'wb') as fd:
            content = utils.decode_file_data(volmap.contents)
            fd.write(content)
        _apply_file_attributes(filename, volmap)

    @validate_volume_provider(supported_providers)
    def update_file(self, context, volmap, contents):
        """Rewrite the file this volume is, leaving the file itself in place.

        The file is bind mounted into the container, so the container follows
        it by inode: truncating and writing is seen immediately, while writing
        a new file and renaming it over this one would leave the container
        reading a file that no longer exists anywhere.
        """
        mountpoint = mount.get_mountpoint(volmap.volume.uuid)
        filename = '/'.join([mountpoint, volmap.volume.uuid])
        with open(filename, 'wb') as fd:
            fd.write(utils.decode_file_data(contents))
            fd.flush()
            os.fsync(fd.fileno())

    def _remove_local_file(self, volmap):
        mountpoint = mount.get_mountpoint(volmap.volume.uuid)
        # Already gone is what was asked for. Failing on it keeps the mapping,
        # so every retry fails the same way and the record can never go.
        try:
            shutil.rmtree(mountpoint)
        except FileNotFoundError:
            LOG.debug('Local volume directory %s is already gone', mountpoint)

    @validate_volume_provider(supported_providers)
    def detach(self, context, volmap):
        self._remove_local_file(volmap)

    @validate_volume_provider(supported_providers)
    def delete(self, context, volmap):
        self._remove_local_file(volmap)

    @validate_volume_provider(supported_providers)
    def bind_mount(self, context, volmap):
        mountpoint = mount.get_mountpoint(volmap.volume.uuid)
        filename = '/'.join([mountpoint, volmap.volume.uuid])
        return filename, volmap.container_path

    def is_volume_available(self, context, volmap):
        return True, False

    def is_volume_deleted(self, context, volmap):
        return True, False


class EmptyDir(VolumeDriver):
    """A directory that lives and dies with the capsule.

    Kubernetes calls it emptyDir and nearly every workload assumes one: a
    sidecar writing where another reads, a cache directory, a socket two
    processes meet on. It is also what makes an image with a read-only root
    filesystem usable, which is most of the well-built ones.

    Every container of the capsule that mounts it gets the same directory --
    the sharing is the point, not a side effect -- and it goes when the capsule
    does.
    """

    supported_providers = ['emptydir']

    # An emptyDir is writable by whoever the containers run as, and a capsule
    # does not say who that is until its image does. A kubelet solves this the
    # same way: the directory is world-writable unless an fsGroup narrows it.
    # Anything stricter and a container running as a non-root user -- which is
    # every image worth running -- cannot write to its own scratch space.
    MODE = 0o777

    @validate_volume_provider(supported_providers)
    def attach(self, context, volmap):
        """Nothing yet: which kind it is depends on who will mount it.

        The directory, or what stands for it, is made by the first mount.
        """

    def _detach(self, volmap):
        guest_volume.unregister(volmap.volume.uuid)
        path = self._path(volmap)
        if os.path.ismount(path):
            try:
                utils.execute('umount', path, run_as_root=True)
            except Exception as e:
                # Removing the directory is still right; leaving it would
                # leak one per capsule.
                LOG.debug("Could not unmount %(path)s: %(err)s",
                          {'path': path, 'err': e})
        for left in {path, self._image_dir(volmap)}:
            if os.path.exists(left):
                shutil.rmtree(left, ignore_errors=True)

    @validate_volume_provider(supported_providers)
    def detach(self, context, volmap):
        self._detach(volmap)

    @validate_volume_provider(supported_providers)
    def delete(self, context, volmap):
        self._detach(volmap)

    @validate_volume_provider(supported_providers)
    def bind_mount(self, context, volmap):
        """The directory on the node, made if this is its first mount."""
        path = self._path(volmap)
        fileutils.ensure_tree(path)
        if os.path.ismount(path):
            # Another container of the capsule got here first. Mounting a
            # tmpfs over itself would hide what it has written.
            return path, volmap.container_path
        os.chmod(path, self.MODE)
        if self._medium(volmap) == 'Memory':
            # tmpfs: what a caller asking for Memory wants -- speed, and
            # content that never reaches a disk. The size limit is real here
            # because the kernel enforces it. On a directory on the node
            # nothing can.
            opts = ['mode=%o' % self.MODE]
            limit = self._size_limit(volmap)
            if limit:
                opts.append('size=%d' % limit)
            utils.execute('mount', '-t', 'tmpfs', '-o', ','.join(opts),
                          'tmpfs', path, run_as_root=True)
        return path, volmap.container_path

    @validate_volume_provider(supported_providers)
    def guest_mount(self, context, volmap):
        """The bind source that stands for this volume inside the VM.

        None for one that was made on the node, before its runtime was said
        to take it: its files are there, and other containers of the capsule
        may have it mounted. It stays a directory on the node.
        """
        path = self._path(volmap)
        before = os.path.isdir(path)
        sub_path = getattr(volmap, 'sub_path', None)
        limit = self._size_limit(volmap)
        if self._medium(volmap) == 'Memory':
            if before:
                return None
            return guest_volume.register_tmpfs(
                volmap.volume.uuid, volmap.uuid, self.MODE, size=limit,
                sub_path=sub_path)
        with lockutils.lock('zun-empty-dir-%s' % volmap.volume.uuid):
            if not before:
                path = self._image_dir(volmap)
            image = os.path.join(path, guest_volume.IMAGE)
            if not os.path.isdir(path):
                asked = limit or CONF.volume.empty_dir_size * units.Gi
                largest = CONF.volume.empty_dir_max_size * units.Gi
                guest_volume.make_image(
                    path, guest_volume.image_size(min(asked, largest)),
                    self.MODE)
            elif not os.path.isfile(image):
                return None
        return guest_volume.register_disk(
            volmap.volume.uuid, volmap.uuid, image, sub_path=sub_path)

    def is_volume_available(self, context, volmap):
        return True, False

    def is_volume_deleted(self, context, volmap):
        return True, False

    @staticmethod
    def _path(volmap):
        return mount.get_mountpoint(volmap.volume.uuid)

    @staticmethod
    def _image_dir(volmap):
        return os.path.join(
            CONF.volume.empty_dir_image_dir or CONF.volume.volume_dir,
            volmap.volume.uuid)

    @staticmethod
    def _options(volmap):
        raw = volmap.volume.contents
        if not raw:
            return {}
        try:
            return jsonutils.loads(raw)
        except ValueError:
            return {}

    @classmethod
    def _medium(cls, volmap):
        return cls._options(volmap).get('medium') or ''

    @classmethod
    def _size_limit(cls, volmap):
        try:
            return int(cls._options(volmap).get('sizeLimit') or 0)
        except (TypeError, ValueError):
            return 0


class NFS(VolumeDriver):
    """A shared filesystem, mounted on the node and bind mounted in.

    What backs a ReadWriteMany claim: several capsules, on several nodes,
    reading and writing the same files. A Cinder volume cannot be this --
    multiattach shares the block device, not a filesystem, and two writers
    corrupt it.

    The mount happens on the node, so the node is what Manila authorises. That
    is the deliberate, uncomfortable part of this design: the grant is a /32
    for this node, made with the tenant's own token when a capsule needing the
    share lands here, and withdrawn when the last mount of that share on this
    node goes. The grant set is always exactly the nodes running the tenant's
    pods -- never a subnet, never a standing allowance.
    """

    supported_providers = ['nfs']

    # MOUNT_TIMEOUT bounds the mount syscall. An unreachable NFS server hangs
    # a plain mount for minutes, and zun-compute is one process of green
    # threads: a hung mount starves the heartbeat, and a node that misses its
    # heartbeat is refused every operation. The same failure this codebase has
    # already paid for once, from a different direction.
    MOUNT_TIMEOUT = '60'

    @validate_volume_provider(supported_providers)
    def guest_mount(self, context, volmap):
        """The bind source that stands for this mount of the export in a VM.

        None without a storage network for the VM to mount it over, and for
        an export the node has mounted: that VM was started without the
        interface, and keeps the mount it has.
        """
        if (not storage_network.configured() or
                self.is_node_mounted(context, volmap)):
            return None
        opts = self._options(volmap)
        export = opts.get('export') or ''
        host, address = storage_network.server_address(export)
        known = CONF.volume.storage_tls_export_hosts
        if storage_tls.enabled() and known and host not in known:
            # Before a rule is asked for that this share's server would
            # only fail.
            LOG.error('Share %(share)s is exported by %(host)s, not by the '
                      'file server that goes by certificates',
                      {'share': opts.get('shareID'), 'host': host})
            raise exception.VolumeNotPrepared(
                reasons.SHARE_TAKES_NO_CERTIFICATE)
        options = []
        if CONF.volume.storage_server_port:
            options.append('port=%d' % CONF.volume.storage_server_port)
        if storage_tls.enabled():
            options.extend(storage_tls.MOUNT_OPTIONS)
        return guest_volume.register_nfs(
            volmap.volume.uuid, volmap.uuid,
            self._export_at(export, host, address), address,
            fs_group=opts.get('fsGroup'),
            sub_path=getattr(volmap, 'sub_path', None),
            options=options)

    @validate_volume_provider(supported_providers)
    def is_node_mounted(self, context, volmap):
        return os.path.isdir(mount.get_mountpoint(volmap.volume.uuid))

    def share_id(self, volmap):
        return self._options(volmap).get('shareID')

    @staticmethod
    def _export_at(export, host, address):
        path = export.split(']:' if export.startswith('[') else ':', 1)[1]
        return '%s:%s' % ('[%s]' % address if ':' in address else address,
                          path)

    @validate_volume_provider(supported_providers)
    def attach(self, context, volmap, in_guest=False):
        """Mount the export on the node, unless the VM is to mount it.

        in_guest: only what the tenant asked for is checked here. The access
        is granted with the VM's port (see the CRI driver).
        """
        opts = self._options(volmap)
        export = opts.get('export')
        if not export:
            raise exception.VolumeNotPrepared(_(
                'an nfs volume names no export to mount'))
        if in_guest:
            self._refuse_unless_shares_own(context, opts.get('shareID'),
                                           export, volmap.project_id)
            return

        # ⚠️ Both checks refuse rather than warn, and both default to
        # refusing. The property they protect -- that only this platform can
        # read a tenant's files -- is not observable from inside a capsule: a
        # share mounted on a node another tenant's workload can reach looks
        # exactly like a private one, right up until it is read. A refusal is
        # visible to whoever can fix it; the exposure is visible to nobody.
        self._refuse_unless_node_is_ours()

        # One lock per share and node: attach and detach of the same share
        # must not interleave, or two detaches can each see the other's mount
        # still present and both skip the revoke -- leaking the grant forever.
        with lockutils.lock('knaas-share-%s' % (opts.get('shareID') or export)):
            share_id = opts.get('shareID')
            # The directory first: a detach without one takes it that this
            # node was never granted anything.
            path = mount.get_mountpoint(volmap.volume.uuid)
            fileutils.ensure_tree(path)
            if share_id:
                self._refuse_if_grants_are_wider_than_hosts(context, share_id)
                manila.grant(context, share_id,
                             self._local_ip_for(export.split(':', 1)[0]))

            if os.path.ismount(path):
                # Whatever is mounted there must BE this export. A stale mount
                # of something else, silently accepted, hands the capsule a
                # filesystem it never asked for.
                self._validate_mounted(path, export)
            else:
                # nosuid,nodev: the tenant controls every byte of this
                # filesystem, and it is mounted on the host. A setuid binary
                # or a device node in it must mean nothing here.
                try:
                    utils.execute('timeout', self.MOUNT_TIMEOUT,
                                  'mount', '-t', 'nfs',
                                  '-o', 'rw,nosuid,nodev',
                                  export, path, run_as_root=True)
                except exception.CommandError:
                    # The tool's words name this node's paths; the log has
                    # them, and the tenant can act on this much.
                    LOG.exception('Could not mount the export of volume %s',
                                  volmap.volume.uuid)
                    raise exception.VolumeNotPrepared(_(
                        'The NFS export could not be mounted'))
            self._apply_fs_group(opts, path)

    def _refuse_unless_shares_own(self, context, share_id, export,
                                  project_id=None):
        """Refuse an export that is not one of a share the tenant has.

        project_id: the project of the workload. It is not always the
        request's: who moves a capsule off a host without power, or
        rebuilds one, is an operator, and the share is still the tenant's.

        The VM mounts what it is told over a network the tenant has no say
        in. What that is comes from Manila, asked with the tenant's token,
        and not from what a capsule's template claims.
        """
        if not share_id:
            raise exception.VolumeNotPrepared(_(
                'An nfs volume needs the shareID of its share on this host.'))
        try:
            paths = manila.export_paths(context, share_id)
        except exception.ZunException:
            LOG.exception('Could not read the exports of share %s', share_id)
            paths = []
        if export not in paths:
            raise exception.VolumeNotPrepared(_(
                'The export of an nfs volume is not one of share %s.')
                % share_id)
        # The share is granted to every capsule of the project: it has to be
        # the project's own, not one another project made public. What
        # other rules its owner adds is the owner's affair.
        try:
            owner = manila.share_project(context, share_id)
        except exception.ZunException:
            LOG.exception('Could not read share %s', share_id)
            owner = None
        if owner is None or owner != (project_id or context.project_id):
            raise exception.VolumeNotPrepared(_(
                'Share %s is not one of this project.') % share_id)

    @staticmethod
    def _refuse_unless_node_is_ours():
        """Refuse to mount a tenant's files on a node we do not own outright.

        The file server authorises by client address, so the unit of trust is
        the node -- not the capsule, and not the tenant. On a node that runs
        capsules and nothing else, holding the node's identity means being the
        platform. On a node shared with a kubelet or with nova it also means
        being whatever else runs there with host networking, and that is
        somebody else's workload.

        There is a version of this that does not depend on the node: a backend
        where each share carries its own credential, or a mount performed
        inside the guest so the client is the capsule's own address. Until one
        of those exists, the safe shape is the only shape, and it has to be
        declared rather than assumed.
        """
        if not CONF.volume.host_dedicated_to_capsules:
            raise exception.VolumeNotPrepared(_(
                'This node does not declare itself dedicated to capsules, so '
                'it will not mount a shared filesystem: the file server '
                'authorises the node, and anything else running here with the '
                'node\'s identity would be able to read these files. Set '
                '[volume] host_dedicated_to_capsules on a node that carries no '
                'other tenant workload.'))

    @staticmethod
    def _refuse_if_grants_are_wider_than_hosts(context, share_id):
        """Refuse when someone has opened the share to more than single hosts.

        Every grant this driver makes is a /32 for one node, withdrawn when the
        last mount there goes. That is the whole of the isolation a
        host-mounted share has. One subnet rule -- added by hand, by another
        tool, by an operator solving a different problem -- replaces it with
        nothing, and no capsule can tell.

        Mounting anyway would make the platform a participant in an isolation
        it knows is not there.
        """
        wide = []
        for rule in manila.access_rules(context, share_id):
            target = (rule.get('access_to') or '').strip()
            if rule.get('access_type') != 'ip':
                # A different authorisation model entirely. Not ours to judge
                # as safe.
                wide.append('%s:%s' % (rule.get('access_type'), target))
                continue
            if '/' in target and not target.endswith('/32'):
                wide.append(target)
        if wide:
            raise exception.VolumeNotPrepared(_(
                'Share %(share)s is reachable from more than single hosts '
                '(%(rules)s), which is wider than the access this platform '
                'grants and withdraws per node. Refusing to mount it rather '
                'than treat it as isolated.')
                % {'share': share_id, 'rules': ', '.join(sorted(wide))})

    @staticmethod
    def _validate_mounted(path, export):
        try:
            with open('/proc/mounts') as f:
                for line in f:
                    fields = line.split()
                    if len(fields) > 1 and fields[1] == path:
                        if fields[0] != export:
                            raise exception.ZunException(_(
                                '%(path)s already carries a mount of '
                                '%(other)s, not %(export)s')
                                % {'path': path, 'other': fields[0],
                                   'export': export})
                        return
        except OSError:
            pass

    @staticmethod
    def _apply_fs_group(opts, path):
        try:
            fs_group = int(opts.get('fsGroup') or 0)
        except (TypeError, ValueError):
            return
        if fs_group <= 0:
            return
        try:
            utils.execute('chown', ':%d' % fs_group, path, run_as_root=True)
            utils.execute('chmod', 'g+rwxs', path, run_as_root=True)
        except Exception as e:
            # A server exporting with root squash refuses this. The share may
            # still be writable through its export options; failing the mount
            # over ownership would help nobody.
            LOG.warning('could not apply fsGroup to %(path)s: %(err)s',
                        {'path': path, 'err': e})

    def _detach(self, context, volmap):
        opts = self._options(volmap)
        export = opts.get('export')
        with lockutils.lock('knaas-share-%s' % (opts.get('shareID') or export)):
            self._detach_locked(context, volmap, opts, export)

    def _detach_locked(self, context, volmap, opts, export):
        guest_volume.unregister(volmap.volume.uuid)
        path = mount.get_mountpoint(volmap.volume.uuid)
        if not os.path.isdir(path):
            # Never mounted on this node, so never granted to it.
            return
        if os.path.ismount(path):
            try:
                utils.execute('umount', path, run_as_root=True)
            except Exception as e:
                LOG.warning('could not unmount %(path)s: %(err)s',
                            {'path': path, 'err': e})
        if os.path.exists(path):
            shutil.rmtree(path, ignore_errors=True)

        share_id = opts.get('shareID')
        if share_id and export and not self._export_still_mounted(export):
            # The last mount of this share on this node is gone; so is the
            # node's reason to reach it.
            manila.revoke(context, share_id,
                          self._local_ip_for(export.split(':', 1)[0]))

    @staticmethod
    def _export_still_mounted(export):
        """Whether any other mount of this export remains on this node.

        Two capsules of the same tenant on one node mount the same share at
        two mountpoints. Revoking the node's access when the first leaves
        would cut the second off mid-write; the grant goes only when the last
        mount does.
        """
        try:
            with open('/proc/mounts') as f:
                return any(line.split()[0] == export for line in f)
        except OSError:
            # If the mount table cannot be read, keeping the grant is the
            # smaller wrong.
            return True

    @staticmethod
    def _local_ip_for(host):
        """The address this node reaches the share server from.

        That is the address the server sees and the one the access rule must
        name. Asking the routing table beats asking a config option, which
        would be wrong on any node with more than one interface.
        """
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((host, 2049))
            return s.getsockname()[0]
        finally:
            s.close()

    @validate_volume_provider(supported_providers)
    def detach(self, context, volmap):
        self._detach(context, volmap)

    @validate_volume_provider(supported_providers)
    def delete(self, context, volmap):
        self._detach(context, volmap)

    @validate_volume_provider(supported_providers)
    def bind_mount(self, context, volmap):
        return mount.get_mountpoint(volmap.volume.uuid), volmap.container_path

    def is_volume_available(self, context, volmap):
        return True, False

    def is_volume_deleted(self, context, volmap):
        return True, False

    @staticmethod
    def _options(volmap):
        raw = volmap.volume.contents
        if not raw:
            return {}
        try:
            return jsonutils.loads(raw)
        except ValueError:
            return {}


class Cinder(VolumeDriver):

    supported_providers = [
        'cinder'
    ]

    @validate_volume_provider(supported_providers)
    def attach(self, context, volmap, block_passthrough=False):
        """Connect the volume, and mount it here or hand it on as a device.

        block_passthrough: the container is a Kata VM that takes the volume
        as a block device (see zun.volume.passthrough); the node connects it
        and never mounts it. In a capsule every mount of the volume has a
        registration of its own besides, made by guest_mount when its
        container is.
        """
        cinder = cinder_workflow.CinderWorkflow(context)
        first_attach = not volmap.connection_info
        devpath = self._connect(context, volmap, cinder)

        try:
            if block_passthrough:
                self._pass_through(volmap, devpath, first_attach)
            else:
                self._mount_device(volmap, devpath)
        except Exception:
            with excutils.save_and_reraise_exception():
                LOG.exception("Failed to prepare the volume device")
                passthrough.unregister(volmap.volume.uuid)
                try:
                    cinder.detach_volume(context, volmap)
                except Exception:
                    LOG.exception("Failed to detach volume")

    def _connect(self, context, volmap, cinder):
        if volmap.connection_info:
            # this is a re-attach of the volume
            connection_info = jsonutils.loads(volmap.connection_info)
            device_info = cinder._connect_volume(connection_info)
            connection_info['data']['device_path'] = device_info['path']
            try:
                volmap.connection_info = jsonutils.dumps(connection_info)
            except TypeError:
                pass
            volmap.save(context)
            return connection_info['data']['device_path']
        # this is the first time to attach the volume
        return cinder.attach_volume(volmap)

    def _pass_through(self, volmap, devpath, first_attach):
        device = passthrough.block_device(devpath)
        # A blank volume gets a filesystem on its first attach to this
        # container, whoever made it: the node mount formats a volume it
        # cannot mount, and a tenant attaching a new volume of their own
        # expects the same. ⚠️ Only a blank one -- the node mount's
        # mkfs-when-mount-fails also wipes a volume holding a filesystem
        # it does not know; here a volume with any signature is left as
        # it is, and a filesystem the VM cannot mount fails the start.
        # Probing is skipped on a re-attach: by then the device holds what
        # the workload wrote, and the node has no business reading it.
        if first_attach:
            passthrough.format_if_blank(device, CONF.volume.fstype)
        passthrough.register(volmap.volume.uuid, volmap.cinder_volume_id,
                             devpath, bool(volmap.read_only),
                             CONF.volume.fstype,
                             qos=passthrough.qos_metadata(
                                 volmap.connection_info))

    @validate_volume_provider(supported_providers)
    def prepare_passthrough(self, context, volmap):
        """Register an attached volume again, just before its VM starts.

        A reboot empties /run, and with it the registration and the bind
        source; a reconnect may give the volume another device node. The
        connection is made again (os-brick leaves a mapping that is already
        there alone) and the registration rewritten from it. Nothing is
        formatted or detached here: a failure fails the start.
        """
        if not volmap.connection_info:
            raise exception.VolumeNotPrepared(_(
                'volume %s has no connection on this node') %
                volmap.volume.uuid)
        cinder = cinder_workflow.CinderWorkflow(context)
        devpath = self._connect(context, volmap, cinder)
        return passthrough.register(
            volmap.volume.uuid, volmap.cinder_volume_id, devpath,
            bool(volmap.read_only), CONF.volume.fstype,
            qos=passthrough.qos_metadata(volmap.connection_info))

    @validate_volume_provider(supported_providers)
    def guest_mount(self, context, volmap):
        """The bind source that stands for this mount of the volume in a VM.

        None for a volume the node has mounted, which it keeps until it is
        attached anew (see is_node_mounted).

        The connection is made again when the device is not there, as after
        a reboot. ⚠️ Only a link is trusted to say so: it carries the name
        of the volume, where a bare device node may by now be another one.
        """
        if self.is_node_mounted(context, volmap):
            return None
        if not volmap.connection_info:
            raise exception.VolumeNotPrepared(_(
                'volume %s has no connection on this node') %
                volmap.volume.uuid)
        devpath = jsonutils.loads(volmap.connection_info).get(
            'data', {}).get('device_path')
        if not (devpath and os.path.islink(devpath) and
                os.path.exists(devpath)):
            cinder = cinder_workflow.CinderWorkflow(context)
            devpath = self._connect(context, volmap, cinder)
        return guest_volume.register_device(
            volmap.volume.uuid, volmap.uuid, devpath, CONF.volume.fstype,
            fs_group=self._fs_group(volmap),
            sub_path=getattr(volmap, 'sub_path', None),
            qos=passthrough.qos_metadata(volmap.connection_info))

    @validate_volume_provider(supported_providers)
    def is_node_mounted(self, context, volmap):
        """Whether this volume was attached by mounting it on the node.

        ⚠️ A volume attached that way before passthrough was turned on stays
        that way. Its mount point is on the node's disk and outlives a
        reboot; a passed-through volume never has one. Switching it over on
        a re-attach would plug into a VM a filesystem the node still has
        mounted, and the two kernels would corrupt it between them.
        """
        return os.path.isdir(mount.get_mountpoint(volmap.volume.uuid))

    @validate_volume_provider(supported_providers)
    def passthrough_source(self, context, volmap):
        if at_start.waiting(volmap):
            return passthrough.make_source(volmap.volume.uuid)
        return passthrough.source_path(volmap.volume.uuid)

    @validate_volume_provider(supported_providers)
    def forget(self, context, volmap):
        """Remove what stood for a volume that was never attached here.

        The volume itself is not looked at: it may be attached to another
        container, on this node even, and is none of this mapping's.
        """
        passthrough.unregister(volmap.volume.uuid)
        guest_volume.unregister(volmap.volume.uuid)
        try:
            os.rmdir(mount.get_mountpoint(volmap.volume.uuid))
        except OSError:
            pass

    def extend(self, context, volmap, requested_gib, sandbox_id=None):
        """Grow the filesystem after Cinder has grown the device.

        Two steps, and the second is ours alone. os-brick makes the kernel see
        the larger device; then the filesystem inside it has to be grown, and
        ⚠️ that step exists here and not in nova because of where the
        filesystem lives. Nova hands a raw device to a virtual machine whose
        guest kernel grows it. This mounts the filesystem on the compute node
        and bind mounts the directory into the capsule, so the node is the only
        place that can -- unless the volume went into a VM here too, that of
        the sandbox `sandbox_id`, whose runtime is then asked to do it.

        Until this runs, a pod sees the old size however large the volume is --
        which looks exactly like an expansion that did not happen.
        """
        if not volmap.connection_info:
            raise exception.ZunException(_(
                'volume %s has no connection on this node') % volmap.volume.uuid)
        conn_info = jsonutils.loads(volmap.connection_info)
        cinder = cinder_workflow.CinderWorkflow(context)
        cinder.extend_volume(conn_info, requested_gib)

        if guest_volume.is_registered(volmap.volume.uuid, volmap.uuid):
            guest_volume.grow(sandbox_id, volmap.volume.uuid, volmap.uuid,
                              requested_gib * units.Gi)
            return

        devpath = conn_info['data'].get('device_path')
        mountpoint = mount.get_mountpoint(volmap.volume.uuid)
        if not devpath or not os.path.ismount(mountpoint):
            # Grown where it is attached but not mounted: nothing to resize
            # here, and the next mount reads the new size anyway.
            return
        # ⚠️ resize2fs on a mounted ext4 grows it online; the same call on an
        # unmounted one also works. What it will not do is shrink, which is
        # why this is only ever reached for a request that is larger.
        utils.execute('resize2fs', devpath, run_as_root=True)

    def _mount_device(self, volmap, devpath):
        mountpoint = mount.get_mountpoint(volmap.volume.uuid)
        fileutils.ensure_tree(mountpoint)
        mount.do_mount(devpath, mountpoint, CONF.volume.fstype)
        self._apply_fs_group(volmap, mountpoint)

    @staticmethod
    def _fs_group(volmap):
        raw = volmap.volume.contents
        if not raw:
            return None
        try:
            fs_group = int(jsonutils.loads(raw).get('fsGroup') or 0)
        except (ValueError, TypeError, AttributeError):
            return None
        return fs_group if fs_group > 0 else None

    @staticmethod
    def _apply_fs_group(volmap, mountpoint):
        """Give the pod's fsGroup ownership of the volume, as a kubelet would.

        A fresh filesystem is root's, mode 0755, and the workload runs as
        whatever user its image says -- almost never root. Without this the
        volume attaches, mounts, and cannot be written to, which reads as an
        application bug on a pod that looks perfectly healthy.

        Group ownership with setgid rather than handing the user the
        directory: it is what a kubelet applies, and it means files created by
        the workload stay reachable by the group when the pod is recreated
        with a different uid.
        """
        fs_group = Cinder._fs_group(volmap)
        if not fs_group:
            return
        utils.execute('chown', '-R', ':%d' % fs_group, mountpoint,
                      run_as_root=True)
        utils.execute('chmod', '-R', 'g+rwX', mountpoint, run_as_root=True)
        utils.execute('chmod', 'g+s', mountpoint, run_as_root=True)

    @validate_volume_provider(supported_providers)
    def detach(self, context, volmap):
        """Unmount or unregister, wait for the device to close, disconnect.

        Decided by what is on the node, not by configuration that may have
        changed since the attach: a mounted volume is unmounted, a
        registered one unregistered. ⚠️ Only after no process has the device
        open is it disconnected -- for a passed-through volume that is the
        VMM, which may outlive the container it ran by a moment.
        """
        self._unmount_device(volmap)
        device = self._connected_device(volmap)
        if device:
            passthrough.wait_released(
                device, CONF.volume.block_passthrough_release_timeout)
        passthrough.unregister(volmap.volume.uuid)
        guest_volume.unregister(volmap.volume.uuid)
        cinder = cinder_workflow.CinderWorkflow(context)
        cinder.detach_volume(context, volmap)

    @staticmethod
    def _connected_device(volmap):
        if not volmap.connection_info:
            return None
        devpath = jsonutils.loads(volmap.connection_info).get(
            'data', {}).get('device_path')
        if not devpath or not os.path.exists(devpath):
            return None
        return os.path.realpath(devpath)

    @validate_volume_provider(supported_providers)
    def delete(self, context, volmap):
        cinder = cinder_workflow.CinderWorkflow(context)
        cinder.delete_volume(volmap)

    def _unmount_device(self, volmap):
        if hasattr(volmap, 'connection_info'):
            mountpoint = mount.get_mountpoint(volmap.volume.uuid)
            mount.do_unmount(mountpoint)
            # A passed-through volume never had a mount point here.
            if os.path.exists(mountpoint):
                shutil.rmtree(mountpoint)

    @validate_volume_provider(supported_providers)
    def bind_mount(self, context, volmap):
        mountpoint = mount.get_mountpoint(volmap.volume.uuid)
        return mountpoint, volmap.container_path

    @validate_volume_provider(supported_providers)
    def get_volume_status(self, context, volmap):
        ca = cinder_api.CinderAPI(context)
        return ca.get(volmap.cinder_volume_id).status

    @validate_volume_provider(supported_providers)
    def check_multiattach(self, context, volmap):
        ca = cinder_api.CinderAPI(context)
        return ca.get(volmap.cinder_volume_id).multiattach

    @validate_volume_provider(supported_providers)
    def is_volume_available(self, context, volmap):
        status = self.get_volume_status(context, volmap)
        if status == 'available':
            is_available = True
            is_error = False
        elif status == 'in-use':
            multiattach = self.check_multiattach(context, volmap)
            is_available = multiattach
            is_error = False
        elif status == 'error':
            is_available = False
            is_error = True
        else:
            is_available = False
            is_error = False

        return is_available, is_error

    @validate_volume_provider(supported_providers)
    def is_volume_deleted(self, context, volmap):
        try:
            volume = cinder_api.CinderAPI(context).search_volume(
                volmap.cinder_volume_id)
            is_deleted = False
            # Cinder volume error states: 'error', 'error_deleting',
            # 'error_backing-up', 'error_restoring', 'error_extending',
            # all of which start with 'error'
            is_error = True if 'error' in volume.status else False
        except exception.VolumeNotFound:
            is_deleted = True
            is_error = False

        return is_deleted, is_error
