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
project's and in its quota: how large an image may be, and how many are pulled
at once. The third is the node's: ⚠️ a manifest says how large the layers are
as they are sent, and nothing says what they unpack to, so the free space is
watched for as long as a pull lasts and the pull stopped when it runs out.
"""

import contextlib
import datetime
import os
import random
import threading
import time

from oslo_log import log as logging
from oslo_utils import timeutils

from zun.common import context as zun_context
from zun.common import exception
from zun.common import quota
import zun.conf
from zun.db import api as dbapi

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

GiB = 1024 ** 3
# Seconds between two looks at the free space.
_LOOK_EVERY = 0.5
# Seconds a pull is counted for without being renewed, and between renewals.
_LEASE = 120
_RENEW_EVERY = 30
# What a pull may still write when the node was short of room before it and
# has the image: a manifest, or a new one under the same tag.
_LITTLE = 256 * 1024 ** 2
# Seconds an image is left alone after its pull. Its container is being
# created, and nothing uses the image until it is.
_FRESH = 600

_current = threading.local()
_fresh = {}
_fresh_lock = threading.Lock()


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
    limit = quota.QUOTAS.get_project_quotas(
        zun_context.get_admin_context(), project_id,
        usages=False)[resource]['limit']
    return -1 if limit is None else limit


def _expiry():
    return timeutils.utcnow() + datetime.timedelta(seconds=_LEASE)


def _begin(project_id):
    """Count a pull for its project, once there is one to be had."""
    context = zun_context.get_admin_context()
    deadline = time.monotonic() + CONF.compute.image_pull_wait_timeout
    waited = False
    while True:
        # Read each time: a quota that is raised helps who is waiting.
        limit = _limit(project_id, 'image_pulls')
        pull_id = dbapi.begin_image_pull(context, project_id, CONF.host,
                                         limit, _expiry())
        if pull_id is not None:
            return pull_id
        wait = random.uniform(1, 3)
        if limit == 0 or time.monotonic() + wait > deadline:
            raise exception.ImagePullsExceeded()
        if not waited:
            waited = True
            LOG.info('Project %(project)s is pulling %(limit)d images, as '
                     'many as it may; waiting for one to end',
                     {'project': project_id, 'limit': limit})
        time.sleep(wait)


class _Watch(object):
    """Looks after one pull: its place in the count, and the free space."""

    def __init__(self, pull_id, path, floor):
        self._pull_id = pull_id
        self._path = path
        self._floor = floor
        self._cancels = []
        self._lock = threading.Lock()
        self._ended = threading.Event()
        self.stopped = False
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self._thread.start()

    def end(self):
        self._ended.set()
        # ⚠️ Waited for: a renewal after the row was deleted is harmless, a
        # cancel after the pull ended would be of somebody else's.
        self._thread.join()

    def _run(self):
        renewed = time.monotonic()
        while not self._ended.wait(_LOOK_EVERY):
            if self._floor is not None and not self.stopped:
                disk = disk_of(self._path)
                if disk and disk[0] < self._floor:
                    self._stop(disk[0])
            if time.monotonic() - renewed >= _RENEW_EVERY:
                renewed = time.monotonic()
                try:
                    dbapi.renew_image_pull(zun_context.get_admin_context(),
                                           self._pull_id, _expiry())
                except Exception as e:
                    LOG.warning('Could not renew image pull %(id)s: %(err)s',
                                {'id': self._pull_id, 'err': e})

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


@contextlib.contextmanager
def pulling(driver, project_id, ref, size=None):
    """Hold a pull, made in the block, to the limits above.

    driver: the container driver whose runtime keeps the image
    ref: what the runtime is told to pull
    size: returns the bytes of the image's layers, where that can be known

    Raises an ImagePullRefused, whatever the pull itself failed with.
    """
    if size is not None:
        limit = _limit(project_id, 'image_size')
        if limit >= 0:
            has = size()
            if has > limit * GiB:
                raise exception.ImageTooLarge(size=round(has / GiB, 1),
                                              limit=limit)
    pull_id = _begin(project_id)
    try:
        path = driver.image_disk_path()
        watch = _Watch(pull_id, path, _floor(driver, ref, path))
        watch.start()
        _current.watch = watch
        try:
            yield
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
    finally:
        try:
            dbapi.end_image_pull(zun_context.get_admin_context(), pull_id)
        except Exception as e:
            # It expires.
            LOG.warning('Could not end image pull %(id)s: %(err)s',
                        {'id': pull_id, 'err': e})
