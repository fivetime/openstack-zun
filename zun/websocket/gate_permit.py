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

"""What the gate will do for one session, said by zun-compute.

A session's token is opened by zun-wsproxy, which therefore holds the secret
it is made with and could make one. What zun-stream-gate does as root for a
session must not rest on that: a proxy somebody has got into would name any
container on the node. So zun-compute, which was asked for this session by
an API that had checked who asks, seals a permit of its own into the
session, with a key the proxy has no way to: a file of this node's, shared
by zun-compute and the gate and by nothing else. The proxy carries it.

It says which container, and which of the gate's few doings. Nothing the
proxy says beside it is taken for either.
"""

import base64
import hashlib
import hmac
import os
import re
import time

from cryptography import fernet
from oslo_serialization import jsonutils

import zun.conf

CONF = zun.conf.CONF

#: Everything the gate does, each for the one container of the permit.
DOINGS = ('look', 'join', 'read', 'size')

_UUID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-'
                   r'[0-9a-f]{12}$')


class NotOne(Exception):
    """Not a permit of this node's, or one too old, or one for nothing."""


def _key(path):
    """The node's key, made on first use by whoever comes first."""
    try:
        # Exclusive: of two that start together one makes it and the other
        # reads what was made.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, 'wb') as out:
            out.write(fernet.Fernet.generate_key())
    for _again in range(50):
        with open(path, 'rb') as said:
            key = said.read().strip()
        if key:
            return key
        # Made a moment ago and not written yet.
        time.sleep(0.02)
    raise NotOne('the key file is empty')


def seal(payload):
    """A permit carrying `payload`, or None where no gate is deployed."""
    path = CONF.websocket_proxy.gate_key_file
    if not path:
        return None
    return fernet.Fernet(_key(path)).encrypt(
        jsonutils.dump_as_bytes(payload)).decode('ascii')


def _log_mac(uuid, offset, stdout, stderr, until):
    key = hashlib.sha256(
        _key(CONF.websocket_proxy.gate_key_file) + b'/log').digest()
    said = 'read\n%s\n%d\n%d\n%d\n%d' % (uuid, offset, int(bool(stdout)),
                                         int(bool(stderr)), until)
    return base64.urlsafe_b64encode(hmac.new(
        key, said.encode('ascii'), hashlib.sha256).digest()[:16]).decode(
            'ascii').rstrip('=')


def mark_log(uuid, offset, stdout=True, stderr=True):
    """A short permit to read one log from one place; None with no gate.

    A followed log's session is kept in a column that has no room for a
    sealed permit, and there is nothing in one to hide: which log, from
    where and which of its streams are said beside it, and this is the
    node's word that zun-compute said so, good for as long as a token is.
    """
    if not CONF.websocket_proxy.gate_key_file:
        return None
    until = int(time.time()) + CONF.websocket_proxy.exec_token_ttl
    return '%x.%s' % (until, _log_mac(uuid, int(offset), stdout, stderr,
                                      until))


def open_log(said):
    """As open_permit, of what a marked log's session says."""
    if not CONF.websocket_proxy.gate_key_file:
        raise NotOne('no key file is configured')
    try:
        uuid, mark = said['uuid'], said['mark']
        offset = int(said.get('offset', 0))
        stdout, stderr = bool(said.get('stdout', 1)), bool(
            said.get('stderr', 1))
        until, mac = mark.split('.', 1)
        until = int(until, 16)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise NotOne('not a permit')
    if not isinstance(uuid, str) or not _UUID.match(uuid) or offset < 0:
        raise NotOne('not a container')
    if not hmac.compare_digest(
            mac, _log_mac(uuid, offset, stdout, stderr, until)):
        raise NotOne('not a permit')
    if until < time.time():
        raise NotOne('not a permit')
    return uuid, frozenset(['read']), {
        'offset': offset, 'stdout': stdout, 'stderr': stderr}


def _size_mac(uuid, until):
    key = hashlib.sha256(
        _key(CONF.websocket_proxy.gate_key_file) + b'/size').digest()
    return base64.urlsafe_b64encode(hmac.new(
        key, ('size\n%s\n%d' % (uuid, until)).encode('ascii'),
        hashlib.sha256).digest()[:16]).decode('ascii').rstrip('=')


def mark_size(uuid):
    """A short permit to read one terminal's size; None with no gate.

    For the session whose address is kept in a column, as a followed
    log's is: `docker attach` to a terminal that already runs. A key of
    its own, so that a mark for one use is not a mark for the other.
    """
    if not CONF.websocket_proxy.gate_key_file:
        return None
    until = int(time.time()) + CONF.websocket_proxy.exec_token_ttl
    return '%x.%s' % (until, _size_mac(uuid, until))


def open_size(said):
    """As open_permit, of what a session that only sizes says."""
    if not CONF.websocket_proxy.gate_key_file:
        raise NotOne('no key file is configured')
    try:
        uuid, mark = said['uuid'], said['mark']
        until, mac = mark.split('.', 1)
        until = int(until, 16)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise NotOne('not a permit')
    if not isinstance(uuid, str) or not _UUID.match(uuid):
        raise NotOne('not a container')
    if not hmac.compare_digest(mac, _size_mac(uuid, until)):
        raise NotOne('not a permit')
    if until < time.time():
        raise NotOne('not a permit')
    return uuid, frozenset(['size']), {'size_key': uuid}


def open_permit(text):
    """What a permit allows: (uuid or None, doings, the rest of it)."""
    path = CONF.websocket_proxy.gate_key_file
    if not path:
        raise NotOne('no key file is configured')
    try:
        data = fernet.Fernet(_key(path)).decrypt(
            text.encode('ascii'), ttl=CONF.websocket_proxy.exec_token_ttl)
        said = jsonutils.loads(data)
    except (fernet.InvalidToken, UnicodeEncodeError, AttributeError,
            ValueError, OSError):
        raise NotOne('not a permit')
    if not isinstance(said, dict):
        raise NotOne('not a permit')
    may = said.get('may')
    if (not isinstance(may, list) or not may or
            any(doing not in DOINGS for doing in may)):
        raise NotOne('a permit for nothing')
    uuid = said.get('uuid')
    if uuid is not None and (not isinstance(uuid, str) or
                             not _UUID.match(uuid)):
        # It becomes part of a path.
        raise NotOne('not a container')
    if uuid is None and set(may) != {'size'}:
        raise NotOne('not a container')
    return uuid, frozenset(may), said
