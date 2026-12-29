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

"""What this node holds, written down for a collector beside this service.

One file for each container and capsule, saying what the host's stats say
of it without a reading: whose it is, what was allocated to it, its state.
A collector on the node reads them and asks nothing of this service or of
the API, so a tenant's allocation goes on being sampled while this service
is stopped. That is right for as long as it is stopped, because nothing
allocated on a node changes but through the service on it.

It is what nova-compute does by writing an instance's owner and flavor
into the hypervisor's definition of it, which ceilometer reads on the node.

The files are a copy. The database decides what exists; a file that is
missing or left over is put right from it, never the other way round.
"""

import json
import os
import threading
import time

from oslo_log import log as logging
from oslo_utils import timeutils

import zun.conf

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

#: Of the files' layout. A reader skips what it does not know.
SCHEMA = 1

#: Which node this is and when the files were last put right.
NODE = '_node.json'

_SUFFIX = '.json'
_UNFINISHED = '.tmp'

#: How long a removal is remembered, to keep a comparison with the
#: database that began before it from writing the file back.
_REMEMBERED = 600


def for_host(host):
    """The records of this node, or None where none are to be kept."""
    directory = CONF.metering.record_dir
    if not directory:
        return None
    return Records(directory, host)


def _now():
    return timeutils.utcnow(with_timezone=True).isoformat()


class Records(object):

    def __init__(self, directory, host):
        self.directory = directory
        self.host = host
        self._lock = threading.Lock()
        self._written = {}
        self._removed = {}

    def _path(self, name):
        return os.path.join(self.directory, name)

    def _there(self):
        """Make the directory where it is missing, and never again.

        Where it is emptied by a reboot it is made anew, parents and all,
        and each is opened whatever the umask of the service: a collector
        is another user. One that is there is left as it is, since a
        collector has it mounted and would go on seeing the old one.
        """
        missing = []
        path = self.directory
        while path and not os.path.isdir(path):
            missing.append(path)
            path = os.path.dirname(path)
        for path in reversed(missing):
            try:
                os.mkdir(path)
            except FileExistsError:
                continue
            os.chmod(path, 0o755)

    def _put(self, name, body):
        """Write `name` whole: beside it first, on the disk, then moved."""
        self._there()
        unfinished = self._path('.' + name + _UNFINISHED)
        try:
            fd = os.open(unfinished,
                         os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
            try:
                os.write(fd, body.encode('utf-8'))
                os.fchmod(fd, 0o644)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(unfinished, self._path(name))
        except OSError:
            try:
                os.unlink(unfinished)
            except OSError:
                pass
            raise

    def _on_disk(self, uuid):
        """What the file says now, without when it was written."""
        try:
            with open(self._path(uuid + _SUFFIX)) as f:
                found = json.load(f)
        except (OSError, ValueError):
            return None
        if not isinstance(found, dict):
            return None
        found.pop('recorded_at', None)
        return found

    def write(self, entry):
        """Keep `entry`; True if the file was written.

        Left alone while nothing in it changes, so that when it was
        written says when it last changed. One of another node is not
        kept, and what was kept of it goes.
        """
        uuid = entry['uuid']
        if entry.get('host') != self.host:
            self.remove(uuid)
            return False
        body = dict(entry, schema=SCHEMA)
        with self._lock:
            return self._write(uuid, body)

    def _write(self, uuid, body):
        try:
            if uuid not in self._written:
                self._written[uuid] = self._on_disk(uuid)
            if self._written[uuid] == body:
                return False
            self._put(uuid + _SUFFIX, json.dumps(
                dict(body, recorded_at=_now()), sort_keys=True))
        except (OSError, TypeError, ValueError) as exc:
            # Never the failure of whatever was being done to the
            # container; the next comparison with the database retries.
            LOG.warning('The record of %(uuid)s for metering was not '
                        'written: %(why)s', {'uuid': uuid, 'why': exc})
            self._written.pop(uuid, None)
            return False
        self._written[uuid] = body
        return True

    def remove(self, uuid):
        with self._lock:
            self._removed[uuid] = time.monotonic()
            self._unlink(uuid)

    def _unlink(self, uuid):
        self._written.pop(uuid, None)
        try:
            os.unlink(self._path(uuid + _SUFFIX))
        except FileNotFoundError:
            pass
        except OSError as exc:
            LOG.warning('The record of %(uuid)s for metering was not '
                        'removed: %(why)s', {'uuid': uuid, 'why': exc})

    def begin(self):
        """To be asked before the database is read, and given to settle."""
        return time.monotonic()

    def settle(self, began, entries, interval):
        """Make the files what the database said when it was read whole.

        `entries` is everything on this node. One removed since `began`
        is not written back: its list was read before it went.
        """
        with self._lock:
            horizon = time.monotonic() - _REMEMBERED
            self._removed = {u: at for u, at in self._removed.items()
                             if at > horizon}
            wanted = set()
            for entry in entries:
                uuid = entry['uuid']
                if entry.get('host') != self.host:
                    continue
                if self._removed.get(uuid, began - 1) >= began:
                    continue
                wanted.add(uuid)
                self._write(uuid, dict(entry, schema=SCHEMA))
            try:
                self._there()
                names = os.listdir(self.directory)
            except OSError as exc:
                LOG.warning('The records for metering could not be '
                            'looked through: %s', exc)
                return
            for name in names:
                if name.startswith('.') and name.endswith(_UNFINISHED):
                    # A write this lock shows is not under way.
                    try:
                        os.unlink(self._path(name))
                    except OSError:
                        pass
                elif (name.endswith(_SUFFIX) and name != NODE
                        and name[:-len(_SUFFIX)] not in wanted):
                    self._unlink(name[:-len(_SUFFIX)])
            try:
                self._put(NODE, json.dumps(
                    {'schema': SCHEMA, 'host': self.host,
                     'synced_at': _now(), 'interval': interval},
                    sort_keys=True))
            except OSError as exc:
                LOG.warning('When the records for metering were last put '
                            'right was not written: %s', exc)
