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

"""The few things a session needs of its node that only root is given.

zun-wsproxy is what a tenant's bytes reach, so it is run with as little as
can be: an account of its own, nothing of the host. An attach to a CRI
container, and a followed log of one, need the runtime's socket and the
container's log file all the same -- root's, both. This is the service
that has them, beside zun-compute, and what it will do with them is short:

    look   what the runtime says of the session's container
    join   a stream of the runtime's on it, as a url: single use, and
           dialled by the proxy itself, so nothing streamed passes here
    read   what its log has gained
    size   the size left for its terminal

Which container is said by the permit a session opens with, sealed by
zun-compute with a key the proxy does not have (see gate_permit), and by
nothing else. A request is one of the four words above; whatever else is
in it is not read. There is no path, id or command to give: the log's path
is made here from the permit's uuid, the runtime's id is looked up here,
and no command is run by this at all -- the runtime is never asked to exec,
and nothing is spawned.

Plain threads, one for each session, and no eventlet: a read of the
runtime's must not hold anything else up.
"""

import base64
import os
import signal
import socketserver
import threading

import grpc
from oslo_log import log as logging
from oslo_serialization import jsonutils

from zun.common import context as zun_context
from zun.common import exception
import zun.conf
from zun.container.cri import logfiles
from zun.criapi import api_pb2
from zun.criapi import api_pb2_grpc
from zun import objects
from zun.websocket import gate_permit
from zun.websocket import log_follow
from zun.websocket import sizes

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

#: Bytes of one request. A permit is the longest thing said.
MAX_LINE = 16384
#: Bytes of log read for one answer: the rest waits for the next.
READ_LIMIT = 256 * 1024
#: Seconds a session may say nothing. One in use asks several times a
#: second.
IDLE = 120
#: Sessions at once. Past it a new one is turned away, not queued.
MAX_SESSIONS = 1024


def _find(uuid):
    try:
        return objects.Container.get_by_uuid(
            zun_context.get_admin_context(all_projects=True), uuid)
    except exception.ZunException:
        return None


class _Session(object):
    """One permit's doings."""

    def __init__(self, uuid, may, said, runtime, find):
        self.uuid = uuid
        self.may = may
        self.said = said
        self.runtime = runtime
        self.find = find
        self._follower = None
        #: The record, as it was when the container was last seen to run.
        self._known = None

    def do(self, doing):
        if doing not in self.may:
            return {'refused': 'not in the permit'}
        return getattr(self, '_' + doing)()

    def _status(self, container_id):
        try:
            return self.runtime.ContainerStatus(
                api_pb2.ContainerStatusRequest(container_id=container_id),
                timeout=10).status
        except grpc.RpcError as e:
            LOG.info('No state for container %(uuid)s: %(err)s',
                     {'uuid': self.uuid, 'err': e})
            return None

    def _seen(self):
        """(its record, the runtime's state of it); either may be None.

        ⚠️ The record is not read for every look. A session looks several
        times a second for as long as it lasts, and reading it each time
        cost a node's sessions a whole processor between them. It is read
        for the runtime's name of the container, and that is the same
        for as long as the container runs: so it is read again only once
        the runtime no longer says it runs. One started anew has another
        name, and is found then.
        """
        if self._known is not None:
            status = self._status(self._known.container_id)
            if (status is not None and
                    status.state == api_pb2.CONTAINER_RUNNING):
                return self._known, status
        before, self._known = self._known, None
        record = self.find(self.uuid)
        container_id = getattr(record, 'container_id', None)
        if not container_id:
            return None, None
        if before is None or before.container_id != container_id:
            status = self._status(container_id)
        if status is not None and status.state == api_pb2.CONTAINER_RUNNING:
            self._known = record
        return record, status

    def _look(self):
        record, status = self._seen()
        if record is None or status is None:
            return {'gone': True}
        return {'id': record.container_id, 'state': int(status.state),
                'exit_code': int(status.exit_code)}

    def _join(self):
        # Once a session, and so by the record as it is now.
        record = self.find(self.uuid)
        container_id = getattr(record, 'container_id', None)
        if not container_id:
            return {'url': None}
        tty = bool(self.said.get('tty'))
        try:
            url = self.runtime.Attach(api_pb2.AttachRequest(
                container_id=container_id, tty=tty,
                stdin=bool(record.interactive), stdout=True,
                # A terminal merges the two, and asking for both is
                # refused.
                stderr=not tty), timeout=10).url
        except grpc.RpcError as e:
            LOG.info('Could not attach to container %(uuid)s: %(err)s',
                     {'uuid': self.uuid, 'err': e})
            return {'url': None}
        return {'url': url}

    def _read(self):
        if self._follower is None:
            try:
                offset = max(int(self.said.get('offset', 0)), 0)
            except (TypeError, ValueError):
                offset = 0
            self._follower = log_follow.Follower(
                logfiles.current(CONF.cri_log_root, self.uuid), offset,
                stdout=bool(self.said.get('stdout', True)),
                stderr=bool(self.said.get('stderr', True)),
                limit=READ_LIMIT)
        return {'records': [
            [stream.decode('ascii'), base64.b64encode(text).decode('ascii')]
            for stream, text in self._follower.read_records()]}

    def _size(self):
        try:
            found = sizes.read(sizes.root(CONF.cri_log_root),
                               self.said.get('size_key'))
        except ValueError:
            found = None
        return {'size': list(found) if found else None}

    def close(self):
        if self._follower is not None:
            self._follower.close()


class _Handler(socketserver.StreamRequestHandler):

    timeout = IDLE

    def _line(self):
        """One request, or None when it is not one or there is no more."""
        try:
            line = self.rfile.readline(MAX_LINE + 1)
        except OSError:
            return None
        if not line or len(line) > MAX_LINE or not line.endswith(b'\n'):
            return None
        try:
            said = jsonutils.loads(line)
        except ValueError:
            return None
        return said if isinstance(said, dict) else None

    def _answer(self, said):
        try:
            self.wfile.write(jsonutils.dump_as_bytes(said) + b'\n')
            self.wfile.flush()
            return True
        except OSError:
            return False

    def handle(self):
        if not self.server.take():
            self._answer({'refused': 'too many sessions'})
            return
        session = None
        try:
            first = self._line()
            try:
                if first and isinstance(first.get('permit'), str):
                    allowed = gate_permit.open_permit(first['permit'])
                elif first and isinstance(first.get('log'), dict):
                    allowed = gate_permit.open_log(first['log'])
                elif first and isinstance(first.get('size'), dict):
                    allowed = gate_permit.open_size(first['size'])
                else:
                    raise gate_permit.NotOne('no permit')
                session = _Session(
                    *allowed, runtime=self.server.runtime,
                    find=self.server.find)
            except gate_permit.NotOne as e:
                LOG.info('Turned a session away: %s', e)
                self._answer({'refused': 'no permit for this'})
                return
            if not self._answer({'ok': True}):
                return
            while True:
                said = self._line()
                if said is None or not isinstance(said.get('do'), str):
                    return
                try:
                    answer = session.do(said['do'])
                except Exception:
                    LOG.exception('A session of container %s failed',
                                  session.uuid)
                    return
                if not self._answer(answer):
                    return
        finally:
            if session is not None:
                session.close()
            self.server.give()


class Gate(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):

    daemon_threads = True
    request_queue_size = 128

    def __init__(self, path, runtime=None, find=None, group=-1):
        self.path = path
        self.runtime = runtime or api_pb2_grpc.RuntimeServiceStub(
            grpc.insecure_channel(CONF.cri_containerd_address))
        self.find = find or _find
        self._room = threading.BoundedSemaphore(MAX_SESSIONS)
        try:
            # Left by one that ended without a word.
            os.unlink(path)
        except OSError:
            pass
        # Never open to all for a moment: made closed, then given out.
        before = os.umask(0o177)
        try:
            super(Gate, self).__init__(path, _Handler)
        finally:
            os.umask(before)
        if group >= 0:
            os.chown(path, -1, group)
        os.chmod(path, 0o660)

    def take(self):
        return self._room.acquire(blocking=False)

    def give(self):
        self._room.release()

    def server_close(self):
        super(Gate, self).server_close()
        try:
            os.unlink(self.path)
        except OSError:
            pass


def serve():
    path = CONF.websocket_proxy.gate_socket
    if not path or not CONF.websocket_proxy.gate_key_file:
        raise SystemExit('[websocket_proxy] gate_socket and gate_key_file '
                         'have to be set for zun-stream-gate')
    if not path.startswith('/'):
        raise SystemExit('[websocket_proxy] gate_socket is a path')
    # Made now, so that zun-compute finds it whoever was first.
    gate_permit.seal({'may': ['size']})
    server = Gate(path, group=CONF.websocket_proxy.gate_socket_group)
    LOG.info('zun-stream-gate listens on %s', path)

    def leave(_signal, _frame):
        raise SystemExit(0)
    # Asked for: the first process of a container is not ended by a
    # signal it has no handler for, and would be waited for and killed.
    signal.signal(signal.SIGTERM, leave)
    try:
        server.serve_forever()
    finally:
        server.server_close()
