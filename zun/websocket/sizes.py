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

"""A terminal's size, from the call that sets it to the session it is for.

The CRI carries a terminal's size inside the session's stream and has no
call to set it from outside one. Docker's clients set it from outside:
`POST /containers/{id}/resize` and `/exec/{id}/resize` are requests of
their own, and reach zun-compute, while the stream is held by a
zun-wsproxy process on the same node. Without a way from the one to the
other a terminal had no size at all -- `stty size` had nothing to say,
and vi and top nothing to draw on.

So the size is left in a small file on the node, named by the session's
key, and the session looks at it as it goes round. A file and not a
socket: the two are separate services, in separate containers where
they are deployed so, and a directory is what they can both be given.
"""

import os
import re
import tempfile
import time

from oslo_serialization import jsonutils

from zun.websocket import channel

#: Under the log root, which both services are given already.
DIRECTORY = '.sizes'

#: Seconds a size is kept: longer than a session is ever sized over.
KEPT = 24 * 3600

_KEY = re.compile(r'^[0-9a-f][0-9a-f-]{7,63}$')


def root(log_root):
    return os.path.join(log_root, DIRECTORY)


def path(directory, key):
    if not isinstance(key, str) or not _KEY.match(key):
        raise ValueError('not a session key: %r' % (key,))
    return os.path.join(directory, '%s.size' % key)


def tell(directory, key, height, width):
    """Leave the size for the session of this key to find."""
    target = path(directory, key)
    try:
        height, width = int(height), int(width)
    except (TypeError, ValueError):
        raise ValueError('a size is two numbers')
    if height <= 0 or width <= 0:
        raise ValueError('a size has rows and columns')
    os.makedirs(directory, mode=0o755, exist_ok=True)
    _sweep(directory)
    fd, temporary = tempfile.mkstemp(dir=directory, prefix='.')
    try:
        with os.fdopen(fd, 'w') as out:
            out.write('%d %d\n' % (height, width))
        os.chmod(temporary, 0o644)
        os.rename(temporary, target)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def read(directory, key):
    """(height, width) as last told, or None."""
    try:
        with open(path(directory, key)) as said:
            height, width = said.read(64).split()
        height, width = int(height), int(width)
    except (OSError, ValueError):
        return None
    if height <= 0 or width <= 0:
        return None
    return height, width


def forget(directory, key):
    try:
        os.unlink(path(directory, key))
    except (OSError, ValueError):
        pass


def _sweep(directory):
    """Drop what no session will read any more; never fails the caller."""
    before = time.time() - KEPT
    try:
        for name in os.listdir(directory):
            full = os.path.join(directory, name)
            try:
                if os.stat(full).st_mtime < before:
                    os.unlink(full)
            except OSError:
                pass
    except OSError:
        pass


def frame(height, width):
    """The size as the runtime's stream takes it."""
    return channel.frame(channel.RESIZE, jsonutils.dump_as_bytes(
        {'Width': int(width), 'Height': int(height)}))
