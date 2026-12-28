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

"""An answer of the node's that may be too long for one RPC message.

RabbitMQ refuses a message over its max_message_size, 16 MiB by default.
A reply it refuses is only a line in the node's log: the caller hears
nothing and waits its whole time out. What would be refused is compressed,
and what is still too long after that is kept for a moment and fetched in
parts. Everything else is answered as it is.
"""

import base64
import json
import threading
import time
import zlib

from oslo_utils import uuidutils

from zun.common import exception
from zun.common.i18n import _

#: The most one message may take, escaped as it travels.
MESSAGE_MAX = 14 * 1024 * 1024
#: Compressed bytes in one part; a third more in base64, which nothing
#: escapes.
PART = 10 * 1024 * 1024
#: Seconds the parts are kept for a caller that does not come for them.
KEPT_FOR = 60
#: Compressed bytes kept for all callers together.
KEPT_MAX = 256 * 1024 * 1024
#: The most a byte grows to: JSON in a string of JSON, \\u001b.
_GROWTH = 7


def _text(value):
    # Not everything a container writes is text, and what is not cannot
    # be sent: it would be another reply nobody gets.
    return (value.decode('utf-8', 'replace') if isinstance(value, bytes)
            else value)


def _length(result):
    if isinstance(result, str):
        return len(result)
    return sum(len(text) for _stream, text in result)


class Held(object):
    """The parts of long answers not fetched yet, on the node."""

    def __init__(self):
        self._kept = {}
        self._lock = threading.Lock()

    def give(self, result):
        """`result` as it is sent: a text, or [[stream, text], ...]."""
        self._let_go()
        if isinstance(result, bytes):
            result = _text(result)
        elif isinstance(result, list):
            result = [[stream, _text(text)] for stream, text in result]
        else:
            return result
        # In characters: one of several bytes is escaped as one or two.
        if _length(result) * 2 * _GROWTH <= MESSAGE_MAX:
            return result
        encoded = json.dumps(result).encode('ascii')
        if (len(encoded) + encoded.count(b'\\') + encoded.count(b'"') <=
                MESSAGE_MAX):
            return result
        packed = zlib.compress(encoded, 1)
        del encoded
        parts = [packed[at:at + PART] for at in range(0, len(packed), PART)]
        token = None
        if len(parts) > 1:
            token = uuidutils.generate_uuid()
            with self._lock:
                held = sum(len(part) for kept, _at in self._kept.values()
                           for part in kept)
                if held + len(packed) > KEPT_MAX:
                    raise exception.Conflict(_(
                        'Too many long logs are being read from this '
                        'container\'s host at once; try again in a minute'))
                self._kept[token] = (parts, time.monotonic())
        return {'packed': _sent(parts[0]), 'parts': len(parts),
                'token': token}

    def more(self, token, number):
        with self._lock:
            parts, _at = self._kept.get(token, ((), None))
            if number >= len(parts):
                raise exception.Conflict(_(
                    'The rest of this log is no longer kept; read it again'))
            if number == len(parts) - 1:
                del self._kept[token]
            else:
                self._kept[token] = (parts, time.monotonic())
        return _sent(parts[number])

    def _let_go(self):
        since = time.monotonic() - KEPT_FOR
        with self._lock:
            for token in [token for token, (_parts, at) in self._kept.items()
                          if at < since]:
                del self._kept[token]


def _sent(part):
    return base64.b64encode(part).decode('ascii')


def taken(answer, more):
    """What `Held.give` was given, on the side that asked.

    :param more: called with a token and a number for each further part.
    """
    if not isinstance(answer, dict) or 'packed' not in answer:
        return answer
    unpacked = zlib.decompressobj()
    found = [unpacked.decompress(base64.b64decode(answer['packed']))]
    for number in range(1, answer['parts']):
        found.append(unpacked.decompress(
            base64.b64decode(more(answer['token'], number))))
    return json.loads(b''.join(found))
