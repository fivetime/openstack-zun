# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""Following a CRI container's output in the file the runtime writes it to.

The runtime's own stream cannot stand for it. It exists only while the
container runs, so a client that attaches before the start -- `docker run`
without -d does -- was refused, and one that came a moment after the start
had lost what was written until then. It also speaks in channels, a byte
before every message naming stdout or stderr, and those bytes went to the
client as if the container had written them.

The file has everything from the first byte, in order, and is still there
when the container is not. It is read from where it ended when the session
was asked for, so what an earlier run wrote is not said again.
"""

import os
from urllib import parse as urlparse

SCHEME = 'crilog'


def url(uuid, offset, stdout=True, stderr=True, permit=None):
    asked = {'offset': int(offset), 'stdout': int(bool(stdout)),
             'stderr': int(bool(stderr))}
    if permit:
        # For zun-stream-gate, where the proxy reads the log through it.
        asked['permit'] = permit
    return '%s://%s?%s' % (SCHEME, uuid, urlparse.urlencode(asked))


def permit_of(value):
    """The permit such a url carries, or None."""
    parts = urlparse.urlsplit(value or '')
    if parts.scheme != SCHEME:
        return None
    return (urlparse.parse_qs(parts.query).get('permit') or [None])[0]


def parse(value):
    """(uuid, offset, stdout, stderr) of such a url, or None of another."""
    parts = urlparse.urlsplit(value or '')
    if parts.scheme != SCHEME:
        return None
    asked = urlparse.parse_qs(parts.query)

    def number(key, default):
        try:
            return int(asked.get(key, [default])[0])
        except ValueError:
            return default
    return (parts.netloc, max(number('offset', 0), 0),
            bool(number('stdout', 1)), bool(number('stderr', 1)))


def size(path):
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


class Follower(object):
    """What has been written to a log since it was last asked.

    ⚠️ Only whole records are given out: the runtime writes one in more
    than one write, and half of one is not a line of the container's.
    """

    def __init__(self, path, offset=0, stdout=True, stderr=True,
                 limit=None):
        self.path = path
        #: Bytes read at most by one call; the rest is the next call's.
        self.limit = limit
        self.offset = offset
        self.wanted = set()
        if stdout:
            self.wanted.add(b'stdout')
        if stderr:
            self.wanted.add(b'stderr')
        self._fd = None
        self._rest = b''

    def _open(self):
        try:
            self._fd = open(self.path, 'rb')
        except OSError:
            # Not started yet: the runtime makes the file as it starts.
            return False
        if self.offset:
            # Shorter than where it was to be read from: rotated since,
            # and all of this one is new.
            if os.fstat(self._fd.fileno()).st_size >= self.offset:
                self._fd.seek(self.offset)
            self.offset = 0
        return True

    def _moved_aside(self):
        """Whether the file read is no longer the one of that name."""
        try:
            return (os.stat(self.path).st_ino !=
                    os.fstat(self._fd.fileno()).st_ino)
        except OSError:
            return False

    def read(self):
        """The output written since the last call, as the container wrote it.

        A list of byte strings, one for each record.
        """
        return [text for _stream, text in self.read_records()]

    def read_records(self):
        """As read, each with the stream it was written to before it."""
        if self._fd is None and not self._open():
            return []
        data = self._fd.read(self.limit or -1)
        if not data and self._moved_aside():
            # Rotated: what was left of the old one has been read, by the
            # read above or the one before it.
            self._fd.close()
            self._fd = None
            if not self._open():
                return []
            data = self._fd.read(self.limit or -1)
        if not data:
            return []
        lines = (self._rest + data).split(b'\n')
        self._rest = lines.pop()
        return [found for found in map(self._record_of, lines)
                if found is not None]

    def _record_of(self, record):
        parts = record.split(b' ', 3)
        if len(parts) < 3 or parts[1] not in self.wanted:
            return None
        text = parts[3] if len(parts) == 4 else b''
        # A record that is part of a line ends where the runtime cut it,
        # not where the container ended a line.
        if not parts[2].startswith(b'P'):
            text += b'\n'
        return parts[1], text

    def close(self):
        if self._fd is not None:
            self._fd.close()
            self._fd = None
