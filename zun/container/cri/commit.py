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

"""Making an image out of a container, on containerd.

The CRI cannot do this: it runs containers and pulls images and has no
call that turns one into the other. containerd can, through three
services the CRI is a view over -- diff, content and images -- so this
reaches past it the same way pause and resume already do.

What a commit actually is: the files the container wrote, as one more
layer on top of the image it started from. containerd's diff service
computes that layer, which is the part worth delegating -- a deletion
inside a container is a whiteout in the layer, and hand-rolling that
from an overlay upper directory is how a committed image quietly comes
back with files the tenant deleted.

It cannot always be delegated. A snapshotter that bounds the writable
layer keeps it as a filesystem in a file, which only its mount manager
can mount and only while the container's own mount is live; the diff
service is refused it. That layer is made here, from the file's upper
directory, whiteouts and all: see layer_from_directory.
"""

import collections
import gzip
import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zlib

import grpc
from oslo_log import log as logging
from oslo_utils import timeutils
from oslo_utils import uuidutils

from zun.common import exception
from zun.common.i18n import _
from zun.container.cri import imagegroups
from zun.criapi import ctrd_content_pb2
from zun.criapi import ctrd_diff_pb2
from zun.criapi import ctrd_images_pb2
from zun.criapi import snapshots_pb2

LOG = logging.getLogger(__name__)

#: The layer the diff service is asked for. Compressed, because that is
#: what every registry and every runtime expects to find in a manifest.
LAYER_MEDIA_TYPE = 'application/vnd.oci.image.layer.v1.tar+gzip'
#: containerd records the uncompressed digest here, and an image config
#: names layers by that digest rather than by the compressed one. Reading
#: it back beats decompressing the layer again to find out.
UNCOMPRESSED = 'containerd.io/uncompressed'
#: Where the base image's blobs already are. Kept on the committed image
#: because the push happens in a separate call that never sees the
#: container, and without it every layer travels again.
SOURCE_LABEL = 'zun.openstack.org/committed-from'

_MANIFEST_TYPES = ('application/vnd.oci.image.manifest.v1+json',
                   'application/vnd.docker.distribution.manifest.v2+json')
_INDEX_TYPES = ('application/vnd.oci.image.index.v1+json',
                'application/vnd.docker.distribution.manifest.list.v2+json')


def digest_of(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


#: The attributes an overlay keeps its own notes in, on its upper
#: directory. `user.` is what a mount made without privileges uses.
_OVERLAY = ('trusted.overlay.', 'user.overlay.')


def _overlay_note(path, name):
    for prefix in _OVERLAY:
        try:
            return os.getxattr(path, prefix + name, follow_symlinks=False)
        except OSError:
            continue
    return None


_Layer = collections.namedtuple(
    '_Layer', ('media_type', 'digest', 'size', 'annotations'))


class _Counted(object):
    """A file being written, its bytes digested and counted on the way."""

    def __init__(self, out=None):
        self.out = out
        self.digest = hashlib.sha256()
        self.size = 0

    def write(self, data):
        self.digest.update(data)
        self.size += len(data)
        if self.out is not None:
            self.out.write(data)
        return len(data)

    def flush(self):
        if self.out is not None:
            self.out.flush()

    def named(self):
        return 'sha256:' + self.digest.hexdigest()


class _Uncompressed(object):
    """What tarfile writes: digested as it is, and passed on compressed."""

    def __init__(self, compressed):
        self.plain = _Counted()
        self.compressed = compressed

    def write(self, data):
        self.plain.write(data)
        return self.compressed.write(data)


def layer_from_directory(upper, target):
    """Write an overlay's upper directory out as an image layer.

    For the writable layer that is a filesystem in a file, which
    containerd's diff service has no way to mount: the same answer, made
    here. An overlay marks a file removed with a character device 0/0 and
    a directory made anew with an attribute, and an image says the same
    with `.wh.` names; everything else is the file as it is.

    Raises ValueError for a directory the overlay renamed by reference
    (redirect_dir): what it refers to is in the image, and a layer that
    left it out would be an image with the directory empty.

    Answers the layer's digest, size and diff_id. Streamed: a layer is
    as large as whatever the container wrote.
    """
    with open(target, 'wb') as raw:
        blob = _Counted(raw)
        # mtime=0 and no name: the same directory is the same layer.
        with gzip.GzipFile(filename='', mode='wb', fileobj=blob,
                           mtime=0) as packed:
            plain = _Uncompressed(packed)
            with tarfile.open(fileobj=plain, mode='w|',
                              format=tarfile.PAX_FORMAT) as archive:
                _add_directory(archive, upper, '')
    return {'digest': blob.named(), 'size': blob.size,
            'diff_id': plain.plain.named()}


#: What the runtime makes in a container's root for its own mounts to
#: land on. They are in the upper directory because that is where a
#: mount point has to be made, and are none of what the container wrote:
#: committed, the image would hide its own /etc/hosts behind an empty one.
_MOUNTED_OVER_DIRECTORIES = ('proc', 'sys', 'dev')
_MOUNTED_OVER_FILES = ('etc/hosts', 'etc/hostname', 'etc/resolv.conf')


def _mounted_over(inner, status):
    if inner in _MOUNTED_OVER_DIRECTORIES:
        return stat.S_ISDIR(status.st_mode)
    if inner in _MOUNTED_OVER_FILES:
        return stat.S_ISREG(status.st_mode) and status.st_size == 0
    return False


def _add_directory(archive, upper, relative):
    directory = os.path.join(upper, relative)
    for name in sorted(os.listdir(directory)):
        inner = os.path.join(relative, name)
        path = os.path.join(upper, inner)
        status = os.lstat(path)
        if _mounted_over(inner, status):
            continue
        if stat.S_ISCHR(status.st_mode) and status.st_rdev == 0:
            # Removed from the image.
            gone = tarfile.TarInfo(os.path.join(relative, '.wh.' + name))
            gone.mode = 0o600
            archive.addfile(gone)
            continue
        if stat.S_ISSOCK(status.st_mode):
            continue
        if _overlay_note(path, 'redirect') or _overlay_note(path,
                                                            'metacopy'):
            raise ValueError(
                '%s was renamed in a way a layer cannot carry' % inner)
        info = archive.gettarinfo(path, arcname=inner)
        info.uname = info.gname = ''
        attributes = {}
        try:
            names = os.listxattr(path, follow_symlinks=False)
        except OSError:
            names = []
        for attribute in names:
            if attribute.startswith(_OVERLAY):
                continue
            try:
                value = os.getxattr(path, attribute, follow_symlinks=False)
            except OSError:
                continue
            attributes['SCHILY.xattr.' + attribute] = value.decode(
                'utf-8', 'surrogateescape')
        if attributes:
            info.pax_headers = attributes
        if info.isreg():
            with open(path, 'rb') as content:
                archive.addfile(info, content)
        else:
            archive.addfile(info)
        if stat.S_ISDIR(status.st_mode):
            if _overlay_note(path, 'opaque') == b'y':
                # Made anew: nothing the image had there shows through.
                opaque = tarfile.TarInfo(os.path.join(inner, '.wh..wh..opq'))
                opaque.mode = 0o600
                archive.addfile(opaque)
            _add_directory(archive, upper, inner)


class LayersNotHere(Exception):
    """The image a container runs is on this node only as snapshots.

    containerd does not fetch a layer whose snapshot it has already, from
    another image with the same files. The container runs, and an image
    built on it could not be pushed. manifest is the digest of the one
    whose layers have to be fetched.
    """

    def __init__(self, manifest):
        super().__init__(manifest)
        self.manifest = manifest


class Committer(object):
    """One commit, against one node's containerd."""

    def __init__(self, driver, snapshotter, namespace):
        self.driver = driver
        self.snapshotter = snapshotter
        self.ns = namespace

    # ------------------------------------------------------------- blobs

    def read_blob(self, digest):
        chunks = []
        for response in self.driver.content_stub.Read(
                ctrd_content_pb2.ReadContentRequest(digest=digest),
                metadata=self.ns):
            chunks.append(response.data)
        return b''.join(chunks)

    def write_blob(self, data, labels=None):
        """Put one blob in the content store, and say what it is.

        The labels are not decoration: containerd collects content that
        nothing refers to, and a manifest that does not name its config
        and its layers is a manifest whose parts can be collected out
        from under it.
        """
        digest = digest_of(data)
        ref = 'zun-commit-%s' % uuidutils.generate_uuid()

        def requests():
            yield ctrd_content_pb2.WriteContentRequest(
                action=ctrd_content_pb2.WRITE, ref=ref, total=len(data),
                expected=digest, offset=0, data=data, labels=labels or {})
            yield ctrd_content_pb2.WriteContentRequest(
                action=ctrd_content_pb2.COMMIT, ref=ref, total=len(data),
                expected=digest, offset=len(data), labels=labels or {})

        try:
            for _response in self.driver.content_stub.Write(requests(),
                                                            metadata=self.ns):
                pass
        except grpc.RpcError as exc:
            # Content is addressed by what it is, so a blob already in
            # the store is the blob being written. Committing the same
            # container twice writes the same config, and that is a
            # success with nothing left to do rather than a collision.
            if exc.code() != grpc.StatusCode.ALREADY_EXISTS:
                raise
            LOG.debug('content %s was already in the store', digest)
        return {'mediaType': None, 'digest': digest, 'size': len(data)}

    def write_blob_file(self, path, digest, size, labels=None):
        """Put a file in the content store, a piece at a time."""
        ref = 'zun-commit-%s' % uuidutils.generate_uuid()

        def requests():
            offset = 0
            with open(path, 'rb') as content:
                while True:
                    piece = content.read(1 << 20)
                    if not piece:
                        break
                    yield ctrd_content_pb2.WriteContentRequest(
                        action=ctrd_content_pb2.WRITE, ref=ref, total=size,
                        offset=offset, data=piece)
                    offset += len(piece)
            yield ctrd_content_pb2.WriteContentRequest(
                action=ctrd_content_pb2.COMMIT, ref=ref, total=size,
                expected=digest, offset=offset, labels=labels or {})

        try:
            for _response in self.driver.content_stub.Write(requests(),
                                                            metadata=self.ns):
                pass
        except grpc.RpcError as exc:
            if exc.code() != grpc.StatusCode.ALREADY_EXISTS:
                raise

    # ------------------------------------------------------------- layer

    def layer_of_image(self, image, workdir):
        """The layer of a writable layer that is a filesystem in a file.

        Read from a copy: the file is the disk of a machine that is
        running, and mounting it here as well would be two kernels on
        one filesystem. The copy is mounted so that its journal is
        replayed -- what the guest had committed and not yet put in
        place is in there -- and is sparse, so it costs what the
        container wrote and not the size it is bounded to.
        """
        os.makedirs(workdir, mode=0o700, exist_ok=True)
        scratch = tempfile.mkdtemp(dir=workdir, prefix='commit-')
        copy = os.path.join(scratch, 'layer.img')
        mounted = os.path.join(scratch, 'mnt')
        packed = os.path.join(scratch, 'layer.tar.gz')
        os.mkdir(mounted)
        is_mounted = False
        try:
            subprocess.check_output(
                ['cp', '--sparse=always', '--reflink=auto', image, copy],
                stderr=subprocess.STDOUT)
            subprocess.check_output(
                # Not read-only: the journal could not be replayed.
                ['mount', '-o', 'loop,nodev,nosuid,noexec', copy, mounted],
                stderr=subprocess.STDOUT)
            is_mounted = True
            upper = os.path.join(mounted, 'upper')
            if not os.path.isdir(upper):
                raise exception.ZunException(_(
                    'The writable layer has no upper directory'))
            try:
                made = layer_from_directory(upper, packed)
            except ValueError as exc:
                raise exception.ZunException(_('Cannot commit: %s') % exc)
            self.write_blob_file(packed, made['digest'], made['size'],
                                 labels={UNCOMPRESSED: made['diff_id']})
        except subprocess.CalledProcessError as exc:
            raise exception.ZunException(_(
                'Could not read the writable layer: %s')
                % (exc.output or b'').decode('utf-8', 'replace').strip())
        finally:
            if is_mounted:
                subprocess.call(['umount', '-d', mounted])
            shutil.rmtree(scratch, ignore_errors=True)
        return _Layer(LAYER_MEDIA_TYPE, made['digest'], made['size'],
                      {UNCOMPRESSED: made['diff_id']})

    def diff_layer(self, container_id):
        """The layer holding everything this container wrote.

        Asked of containerd rather than assembled here: the difference
        between two mounts is exactly what its diff service is for, and
        it is the only thing that gets whiteouts right.
        """
        info = self.driver.snapshot_stub.Stat(
            snapshots_pb2.StatSnapshotRequest(
                snapshotter=self.snapshotter, key=container_id),
            metadata=self.ns).info
        view = 'zun-commit-%s' % uuidutils.generate_uuid()
        lower = self.driver.snapshot_stub.View(
            snapshots_pb2.ViewSnapshotRequest(
                snapshotter=self.snapshotter, key=view,
                parent=info.parent), metadata=self.ns).mounts
        try:
            upper = self.driver.snapshot_stub.Mounts(
                snapshots_pb2.MountsRequest(
                    snapshotter=self.snapshotter, key=container_id),
                metadata=self.ns).mounts
            response = self.driver.diff_stub.Diff(
                ctrd_diff_pb2.DiffRequest(
                    left=[_mount(m) for m in lower],
                    right=[_mount(m) for m in upper],
                    media_type=LAYER_MEDIA_TYPE,
                    ref='zun-commit-%s' % uuidutils.generate_uuid()),
                metadata=self.ns)
        finally:
            try:
                self.driver.snapshot_stub.Remove(
                    snapshots_pb2.RemoveSnapshotRequest(
                        snapshotter=self.snapshotter, key=view),
                    metadata=self.ns)
            except Exception as exc:                        # noqa: BLE001
                LOG.warning('Could not remove the temporary snapshot '
                            '%(key)s: %(err)s', {'key': view, 'err': exc})
        return response.diff

    # ---------------------------------------------------------- assembly

    def base_manifest(self, image_name):
        """The manifest of the image a container was started from.

        Returns its media type, what it says, and its digest.

        An image may be stored as an index over several platforms; a
        commit is of one container on one machine, so the manifest for
        this node's platform is the one to build on.
        """
        target = self.driver.ctrd_image_stub.Get(
            ctrd_images_pb2.GetImageRequest(name=image_name),
            metadata=self.ns).image.target
        if target.media_type in _INDEX_TYPES:
            index = json.loads(self.read_blob(target.digest))
            for entry in index.get('manifests', []):
                platform = entry.get('platform') or {}
                if (platform.get('architecture') == 'amd64'
                        and platform.get('os') == 'linux'):
                    return entry['mediaType'], json.loads(
                        self.read_blob(entry['digest'])), entry['digest']
            raise exception.ZunException(_(
                'Image %s has no manifest for this platform') % image_name)
        if target.media_type not in _MANIFEST_TYPES:
            raise exception.ZunException(_(
                'Image %(image)s is stored as %(type)s, which a commit '
                'cannot build on')
                % {'image': image_name, 'type': target.media_type})
        return (target.media_type, json.loads(self.read_blob(target.digest)),
                target.digest)

    def group_file(self, image_name):
        """/etc/group of an image, read out of its layers; '' for none.

        LayersNotHere when the node has not all of them: which one holds
        the file is known only once those above it were read.
        """
        _type, manifest, digest = self.base_manifest(image_name)
        layers = manifest.get('layers') or []
        if not all(self._has(layer['digest']) for layer in layers):
            raise LayersNotHere(digest)

        def pieces(layer):
            for response in self.driver.content_stub.Read(
                    ctrd_content_pb2.ReadContentRequest(
                        digest=layer['digest']), metadata=self.ns):
                yield response.data

        return imagegroups.of_layers(
            (pieces(layer), layer.get('mediaType') or '')
            for layer in reversed(layers))

    def _has(self, digest):
        try:
            self.driver.content_stub.Info(
                ctrd_content_pb2.InfoRequest(digest=digest),
                metadata=self.ns)
        except grpc.RpcError as exc:
            if exc.code() != grpc.StatusCode.NOT_FOUND:
                raise
            return False
        return True

    def _record(self, image):
        """Name the image. A name in use is moved, as docker's commit does.

        That includes a name left by a commit whose push failed.
        """
        try:
            self.driver.ctrd_image_stub.Create(
                ctrd_images_pb2.CreateImageRequest(image=image),
                metadata=self.ns)
        except grpc.RpcError as exc:
            if exc.code() != grpc.StatusCode.ALREADY_EXISTS:
                raise
            self.driver.ctrd_image_stub.Update(
                ctrd_images_pb2.UpdateImageRequest(image=image),
                metadata=self.ns)

    def diff_id(self, layer):
        """The uncompressed digest of a layer, which the config names it by.

        containerd records it as an annotation when it has one to
        record. When it does not, it is read back out of the layer --
        streamed through the decompressor rather than held, because a
        commit is as large as whatever the container wrote.
        """
        recorded = (layer.annotations or {}).get(UNCOMPRESSED)
        if recorded:
            return recorded
        digest = hashlib.sha256()
        decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)
        for response in self.driver.content_stub.Read(
                ctrd_content_pb2.ReadContentRequest(digest=layer.digest),
                metadata=self.ns):
            digest.update(decompressor.decompress(response.data))
        digest.update(decompressor.flush())
        return 'sha256:' + digest.hexdigest()

    def commit(self, container, name, source=None, message=None,
               author=None, changes=None, layer_image=None, workdir=None,
               started_with=None):
        """Build the image and record it, returning its manifest digest.

        message, author and changes are docker's commit options: the
        history entry's comment, the image's author, and Dockerfile
        instructions applied to the image's config. started_with is what
        the container was given in place of the image's: see
        apply_container.

        Raises LayersNotHere, before anything is written.
        """
        media_type, manifest, digest = self.base_manifest(container.image)
        if not all(self._has(entry['digest'])
                   for entry in manifest.get('layers', [])):
            raise LayersNotHere(digest)

        if layer_image:
            layer = self.layer_of_image(layer_image, workdir)
        else:
            layer = self.diff_layer(container.container_id)
        diff_id = self.diff_id(layer)

        config = json.loads(self.read_blob(manifest['config']['digest']))
        config.setdefault('rootfs', {}).setdefault('diff_ids', [])
        config['rootfs']['diff_ids'].append(diff_id)
        config['created'] = '%sZ' % timeutils.utcnow().replace(
            microsecond=0).isoformat()
        entry = {
            'created': config['created'],
            'created_by': 'zun commit %s' % container.uuid,
            'comment': message or
            'committed from container %s' % container.uuid}
        if author:
            entry['author'] = author
            config['author'] = author
        config.setdefault('history', []).append(entry)
        if not config.get('config'):
            config['config'] = {}
        apply_container(config['config'], started_with or {})
        if changes:
            apply_changes(config['config'], changes)
        config_blob = json.dumps(config, separators=(',', ':')).encode()
        config_desc = self.write_blob(config_blob)

        manifest['config'] = {
            'mediaType': manifest['config']['mediaType'],
            'digest': config_desc['digest'], 'size': config_desc['size']}
        manifest.setdefault('layers', []).append({
            'mediaType': layer.media_type, 'digest': layer.digest,
            'size': layer.size})
        manifest_blob = json.dumps(manifest, separators=(',', ':')).encode()

        # What keeps the parts alive. containerd walks these labels to
        # decide what is still referenced; without them the config and
        # the layers are unreferenced blobs the moment they are written.
        labels = {'containerd.io/gc.ref.content.config':
                  config_desc['digest']}
        for index, entry in enumerate(manifest['layers']):
            labels['containerd.io/gc.ref.content.l.%d' % index] = \
                entry['digest']
        manifest_desc = self.write_blob(manifest_blob, labels=labels)

        self._record(ctrd_images_pb2.Image(
            name=name, labels={SOURCE_LABEL: source} if source else {},
            target=ctrd_images_pb2.Descriptor(
                media_type=media_type, digest=manifest_desc['digest'],
                size=manifest_desc['size'])))
        LOG.info('Committed container %(container)s as %(name)s (%(digest)s)',
                 {'container': container.uuid, 'name': name,
                  'digest': manifest_desc['digest']})
        return manifest_desc['digest']


#: The Dockerfile instructions docker's commit applies (`--change`).
CHANGE_INSTRUCTIONS = ('CMD', 'ENTRYPOINT', 'ENV', 'EXPOSE', 'LABEL',
                       'STOPSIGNAL', 'USER', 'VOLUME', 'WORKDIR')


def _command(argument):
    """The exec form as given, the shell form under /bin/sh -c."""
    text = argument.strip()
    if text.startswith('['):
        try:
            value = json.loads(text)
        except ValueError:
            value = None
        if isinstance(value, list) and all(isinstance(v, str)
                                           for v in value):
            return value
    return ['/bin/sh', '-c', text]


def _pairs(argument, legacy_space):
    """`k=v k2="v 2"`, or the legacy `k v` form ENV and LABEL allow."""
    words = shlex.split(argument)
    if not words:
        raise ValueError('expected key=value')
    if legacy_space and '=' not in words[0]:
        key, _sep, rest = argument.strip().partition(' ')
        if not rest.strip():
            raise ValueError('%s has no value' % key)
        return [(key, rest.strip())]
    out = []
    for word in words:
        key, sep, value = word.partition('=')
        if not sep or not key:
            raise ValueError('expected key=value, got %r' % word)
        out.append((key, value))
    return out


def apply_container(config, started_with):
    """Lay what a container was started with over its image's config.

    As docker's commit, which keeps the container's config: the new image
    runs what the container ran. An entrypoint of the container's own
    leaves nothing of the image's command, as it does in the container.
    """
    if started_with.get('entrypoint'):
        config['Entrypoint'] = started_with['entrypoint']
        config['Cmd'] = started_with.get('command')
    elif started_with.get('command'):
        config['Cmd'] = started_with['command']
    given = started_with.get('environment')
    if given:
        config['Env'] = [
            entry for entry in (config.get('Env') or [])
            if entry.partition('=')[0] not in given
        ] + ['%s=%s' % pair for pair in given.items()]
    if started_with.get('labels'):
        config['Labels'] = dict(config.get('Labels') or {},
                                **started_with['labels'])
    if started_with.get('exposed_ports'):
        config['ExposedPorts'] = dict(
            config.get('ExposedPorts') or {},
            **{port: {} for port in started_with['exposed_ports']})
    for field, key in (('workdir', 'WorkingDir'), ('user', 'User')):
        if started_with.get(field):
            config[key] = started_with[field]


def apply_changes(config, changes):
    """Apply docker commit's --change instructions to an image config.

    Raises ValueError for an instruction docker's commit does not take,
    so that a request is refused rather than half applied.
    """
    for change in changes:
        instruction, _sep, argument = change.strip().partition(' ')
        instruction = instruction.upper()
        argument = argument.strip()
        if instruction not in CHANGE_INSTRUCTIONS:
            raise ValueError('%s is not an instruction commit applies'
                             % instruction)
        if instruction in ('CMD', 'ENTRYPOINT'):
            key = 'Cmd' if instruction == 'CMD' else 'Entrypoint'
            config[key] = _command(argument)
        elif instruction == 'ENV':
            env = [e for e in (config.get('Env') or [])]
            for key, value in _pairs(argument, legacy_space=True):
                env = [e for e in env if e.partition('=')[0] != key]
                env.append('%s=%s' % (key, value))
            config['Env'] = env
        elif instruction == 'LABEL':
            labels = dict(config.get('Labels') or {})
            labels.update(_pairs(argument, legacy_space=True))
            config['Labels'] = labels
        elif instruction == 'EXPOSE':
            ports = dict(config.get('ExposedPorts') or {})
            for port in argument.split():
                if '/' not in port:
                    port += '/tcp'
                ports[port] = {}
            config['ExposedPorts'] = ports
        elif instruction == 'VOLUME':
            volumes = dict(config.get('Volumes') or {})
            paths = (_command(argument) if argument.startswith('[')
                     else argument.split())
            for path in paths:
                volumes[path] = {}
            config['Volumes'] = volumes
        else:
            key = {'STOPSIGNAL': 'StopSignal', 'USER': 'User',
                   'WORKDIR': 'WorkingDir'}[instruction]
            config[key] = argument


def _mount(mount):
    """A mount as the diff service takes it, from what snapshots returned."""
    return ctrd_diff_pb2.Mount(type=mount.type, source=mount.source,
                               target=mount.target,
                               options=list(mount.options))
