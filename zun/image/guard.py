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

"""What keeps the images of one tenant from filling a node for all.

A container's own files have a size limit; the layers of its image have none,
and are on a disk every tenant of the node shares. Two limits are the
project's and in its quota: how large an image may be, and how many a node
pulls at once. ⚠️ Each node counts its own: what is protected is the node, and
a count over all of them would be one row every pull of a project waits for.
The third is the node's: ⚠️ a manifest says how large the layers are
as they are sent, and nothing says what they unpack to, so the free space is
watched for as long as a pull lasts and the pull stopped when it runs out.
"""

import collections
import contextlib
import os
import threading
import time

from oslo_log import log as logging

from zun.common import context as zun_context
from zun.common import exception
from zun.common import quota
import zun.conf
from zun import objects

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

GiB = 1024 ** 3
# Seconds between two looks at the free space.
_LOOK_EVERY = 0.5
# Seconds a project's limits are used for without being read again.
_LIMITS_FOR = 30
# What a pull may still write when the node was short of room before it and
# has the image: a manifest, or a new one under the same tag.
_LITTLE = 256 * 1024 ** 2
# Seconds an image is left alone after its pull. Its container is being
# created, and nothing uses the image until it is.
_FRESH = 600

_current = threading.local()
_fresh = {}
_fresh_lock = threading.Lock()
_limits = {}
# Each project's pulls on this node, those under way first: a pull has its
# turn when fewer than the limit are before it.
_queues = {}
_moved = threading.Condition()


def disk_of(path):
    """(free bytes, used percent) of the file system path is on, or None."""
    if not path:
        return None
    try:
        stat = os.statvfs(path)
    except OSError as e:
        LOG.warning('Could not read the free space of %(path)s, where the '
                    'images are: %(err)s', {'path': path, 'err': e})
        return None
    # As df counts it: what is kept for root is neither free nor in use.
    used = stat.f_blocks - stat.f_bfree
    total = used + stat.f_bavail
    if not total:
        return None
    return stat.f_bavail * stat.f_frsize, 100.0 * used / total


def is_fresh(image_id):
    """Whether an image was pulled just now, by its id on this node."""
    with _fresh_lock:
        now = time.monotonic()
        for key in [k for k, until in _fresh.items() if until < now]:
            del _fresh[key]
        return image_id in _fresh


def _limit(project_id, resource):
    now = time.monotonic()
    limits, until = _limits.get(project_id, (None, 0))
    if limits is None or until < now:
        limits = quota.QUOTAS.get_project_quotas(
            zun_context.get_admin_context(), project_id, usages=False)
        for key in [k for k, v in list(_limits.items()) if v[1] < now]:
            _limits.pop(key, None)
        _limits[project_id] = limits, now + _LIMITS_FOR
    limit = limits[resource]['limit']
    return -1 if limit is None else limit


@contextlib.contextmanager
def _turn(project_id):
    """Wait until this node may pull one more image for a project."""
    pull = object()
    deadline = time.monotonic() + CONF.compute.image_pull_wait_timeout
    waited = False
    with _moved:
        _queues.setdefault(project_id, collections.deque()).append(pull)
    try:
        while True:
            # Read each time, outside of the lock: a quota that is raised
            # helps who is waiting.
            limit = _limit(project_id, 'image_pulls')
            with _moved:
                if limit < 0 or _queues[project_id].index(pull) < limit:
                    break
                left = deadline - time.monotonic()
                if limit == 0 or left <= 0:
                    raise exception.ImagePullsExceeded()
                if not waited:
                    waited = True
                    LOG.info('This node is pulling %(limit)d images for '
                             'project %(project)s, as many as it may; '
                             'waiting for one to end',
                             {'project': project_id, 'limit': limit})
                _moved.wait(min(left, _LIMITS_FOR))
        yield
    finally:
        with _moved:
            _queues[project_id].remove(pull)
            if not _queues[project_id]:
                del _queues[project_id]
            _moved.notify_all()


class _Watch(object):
    """Looks after the free space during one pull."""

    def __init__(self, path, floor):
        self._path = path
        self._floor = floor
        self._cancels = []
        self._lock = threading.Lock()
        self._ended = threading.Event()
        self.stopped = False
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        if self._floor is not None:
            self._thread.start()

    def end(self):
        self._ended.set()
        # ⚠️ Waited for: a cancel after the pull ended would be of somebody
        # else's.
        if self._floor is not None:
            self._thread.join()

    def _run(self):
        while not self._ended.wait(_LOOK_EVERY):
            disk = disk_of(self._path)
            if disk and disk[0] < self._floor:
                self._stop(disk[0])
                return

    def _stop(self, free):
        LOG.warning('Stopping an image pull: %(path)s has %(free)d MiB left, '
                    'and %(floor)d are to stay free',
                    {'path': self._path, 'free': free >> 20,
                     'floor': self._floor >> 20})
        with self._lock:
            self.stopped = True
            cancels = list(self._cancels)
        for cancel in cancels:
            self._cancel(cancel)

    @staticmethod
    def _cancel(cancel):
        try:
            cancel()
        except Exception as e:
            LOG.warning('Could not stop an image pull: %s', e)

    def add(self, cancel):
        with self._lock:
            self._cancels.append(cancel)
            stopped = self.stopped
        if stopped:
            self._cancel(cancel)

    def remove(self, cancel):
        with self._lock:
            self._cancels.remove(cancel)


@contextlib.contextmanager
def stopped_by(cancel):
    """Name what stops the pull made in the block, from another thread."""
    watch = getattr(_current, 'watch', None)
    if watch is None:
        yield
        return
    watch.add(cancel)
    try:
        yield
    finally:
        watch.remove(cancel)


def _floor(driver, ref, path):
    """How many bytes have to stay free during a pull, or None."""
    percent = CONF.compute.image_disk_reserve_percent
    disk = disk_of(path) if percent else None
    if disk is None:
        return None
    stat = os.statvfs(path)
    reserve = stat.f_blocks * stat.f_frsize * percent // 100
    if disk[0] >= reserve:
        return reserve
    if not driver.local_image_id(ref):
        LOG.warning('Not pulling %(ref)s: %(path)s has %(free)d MiB left, '
                    'and %(floor)d are to stay free',
                    {'ref': ref, 'path': path, 'free': disk[0] >> 20,
                     'floor': reserve >> 20})
        raise exception.NoRoomForImage()
    # A container that is started again pulls what the node has.
    return max(disk[0] - _LITTLE, 0)


_PACKED = '_packed_image'
_BLOCK = 4096


def room(container):
    """The bytes a container's disk has for its image, or None for any.

    None unless disk_holds_image. A capsule's own image is the operator's,
    and a container that asked for no size is held to none.
    """
    if not CONF.disk_holds_image or isinstance(container, objects.Capsule):
        return None
    disk = getattr(container, 'disk', None)
    return int(disk) * GiB if disk else None


def note_packed(container, packed):
    """Keep what pulling() gave for the container about to be made.

    On the object and not its record: the image is looked for again before
    every time a container is made of it.
    """
    setattr(container, _PACKED, packed)


def packed(container):
    return getattr(container, _PACKED, None)


def writable(container, packed):
    """The bytes a container may write, or None where it has no size.

    packed: the bytes of its image's layers as sent, or None if unknown.
    """
    disk = getattr(container, 'disk', None)
    if not disk:
        return None
    whole = int(disk) * GiB
    if room(container) is None or not packed:
        return whole
    # More than nothing: pulling() refused an image this large. In whole
    # blocks: the size becomes that of a file a VM opens as a disk, and an
    # XFS copy that shares its blocks is refused with a part of one.
    return max(whole - int(packed), 0) // _BLOCK * _BLOCK


@contextlib.contextmanager
def pulling(driver, project_id, ref, size=None, room=None):
    """Hold a pull, made in the block, to the limits above.

    driver: the container driver whose runtime keeps the image
    ref: what the runtime is told to pull
    size: returns the bytes of the image's layers, where that can be known
    room: the bytes the image has to be smaller than (see room()), if any

    Gives the bytes of the image's layers where room was named and they are
    known, else None. Raises an ImagePullRefused, whatever the pull itself
    failed with.
    """
    has = None
    if size is not None:
        limit = _limit(project_id, 'image_size')
        if limit >= 0 or room is not None:
            has = size()
        if limit >= 0 and has > limit * GiB:
            raise exception.ImageTooLarge(size=round(has / GiB, 1),
                                          limit=limit)
        if room is not None and has >= room:
            raise exception.ImageLargerThanDisk(
                size=round(has / GiB, 1), disk=room // GiB,
                least=has // GiB + 1)
    with _turn(project_id):
        path = driver.image_disk_path()
        watch = _Watch(path, _floor(driver, ref, path))
        watch.start()
        _current.watch = watch
        try:
            yield has if room is not None else None
        except Exception as e:
            if watch.stopped:
                raise exception.NoRoomForImage() from e
            raise
        finally:
            _current.watch = None
            watch.end()
        image_id = driver.local_image_id(ref)
        if watch.stopped and not image_id:
            # An answer cut short can look like one that ended.
            raise exception.NoRoomForImage()
        if image_id:
            with _fresh_lock:
                _fresh[image_id] = time.monotonic() + _FRESH
