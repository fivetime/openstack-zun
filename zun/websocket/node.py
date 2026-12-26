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

"""What a session of zun-wsproxy needs of the node it is on.

Whether a CRI container runs, a stream of the runtime's to join, what its
log has gained, the size left for its terminal. Two ways to them: the
proxy's own hands, which takes a proxy that is root on the node, and
zun-stream-gate, which takes a permit (see gate). A session uses whichever
the node is configured for and is the same either way.
"""

import base64
import socket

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
from zun.websocket import log_follow
from zun.websocket import sizes

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

#: Seconds an answer of the gate's is waited for. It asks the runtime with
#: ten.
ANSWER_WAIT = 15


class Unreachable(Exception):
    """The node cannot be asked: no gate, or no permit it takes."""


def through_gate():
    return bool(CONF.websocket_proxy.gate_socket)


def reach(uuid=None, permit=None, offset=0, stdout=True, stderr=True,
          tty=False, size_key=None):
    """The node, for the session of this container."""
    if through_gate():
        if not permit:
            raise Unreachable('this session came without a permit for the '
                              'gate: zun-compute has no gate_key_file')
        return ThroughGate(permit)
    return Direct(uuid, offset=offset, stdout=stdout, stderr=stderr,
                  tty=tty, size_key=size_key)


class Direct(object):
    """With the proxy's own hands."""

    def __init__(self, uuid, offset=0, stdout=True, stderr=True, tty=False,
                 size_key=None):
        self.uuid = uuid
        self.tty = tty
        self.size_key = size_key
        self._follower = None
        self._follows = (offset, stdout, stderr)
        self._runtime = None

    def _container(self):
        return objects.Container.get_by_uuid(
            zun_context.get_admin_context(all_projects=True), self.uuid)

    def _asked(self):
        if self._runtime is None:
            self._runtime = api_pb2_grpc.RuntimeServiceStub(
                grpc.insecure_channel(CONF.cri_containerd_address))
        return self._runtime

    def look(self):
        """(the runtime's id, its state, its exit code), or None."""
        try:
            container_id = self._container().container_id
            status = self._asked().ContainerStatus(
                api_pb2.ContainerStatusRequest(container_id=container_id),
                timeout=10).status
        except (grpc.RpcError, exception.ZunException) as e:
            LOG.info('No state for container %(uuid)s: %(err)s',
                     {'uuid': self.uuid, 'err': e})
            return None
        return container_id, status.state, status.exit_code

    def join(self):
        """A url of the runtime's to attach by, or None."""
        try:
            container = self._container()
            return self._asked().Attach(api_pb2.AttachRequest(
                container_id=container.container_id, tty=self.tty,
                stdin=bool(container.interactive), stdout=True,
                # A terminal merges the two, and asking for both is
                # refused.
                stderr=not self.tty), timeout=10).url
        except (grpc.RpcError, exception.ZunException) as e:
            LOG.info('Could not attach to container %(uuid)s: %(err)s',
                     {'uuid': self.uuid, 'err': e})
            return None

    def read_records(self):
        if self._follower is None:
            offset, stdout, stderr = self._follows
            self._follower = log_follow.Follower(
                logfiles.current(CONF.cri_log_root, self.uuid), offset,
                stdout=stdout, stderr=stderr)
        return self._follower.read_records()

    def size(self):
        if not self.size_key:
            return None
        return sizes.read(sizes.root(CONF.cri_log_root), self.size_key)

    def close(self):
        if self._follower is not None:
            self._follower.close()
            self._follower = None


class ThroughGate(object):
    """By asking zun-stream-gate, which has the hands."""

    def __init__(self, permit):
        self._peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._peer.settimeout(ANSWER_WAIT)
        try:
            self._peer.connect(CONF.websocket_proxy.gate_socket)
            self._answers = self._peer.makefile('rb')
            # A followed log's is short and says the rest beside it: see
            # gate_permit.mark_log.
            # And a terminal's, where all that is asked is its size:
            # gate_permit.mark_size.
            if not isinstance(permit, dict):
                said = {'permit': permit}
            elif permit.get('kind') == 'size':
                said = {'size': permit}
            else:
                said = {'log': permit}
            opened = self._ask(said)
        except OSError as e:
            self._peer.close()
            LOG.warning('zun-stream-gate could not be reached: %s', e)
            raise Unreachable('zun-stream-gate could not be reached')
        if not opened or not opened.get('ok'):
            self.close()
            LOG.warning('zun-stream-gate turned a session away')
            raise Unreachable('zun-stream-gate did not take the permit')

    def _ask(self, said):
        self._peer.sendall(jsonutils.dump_as_bytes(said) + b'\n')
        line = self._answers.readline()
        if not line:
            return None
        return jsonutils.loads(line)

    def _do(self, doing):
        try:
            answer = self._ask({'do': doing})
        except (OSError, ValueError) as e:
            LOG.info('zun-stream-gate did not answer %(doing)s: %(err)s',
                     {'doing': doing, 'err': e})
            return {}
        return answer if isinstance(answer, dict) else {}

    def look(self):
        said = self._do('look')
        if 'id' not in said:
            return None
        return said['id'], said.get('state'), said.get('exit_code')

    def join(self):
        return self._do('join').get('url')

    def read_records(self):
        return [(stream.encode('ascii'), base64.b64decode(text))
                for stream, text in self._do('read').get('records') or ()]

    def size(self):
        found = self._do('size').get('size')
        return tuple(found) if found else None

    def close(self):
        for closing in (getattr(self, '_answers', None), self._peer):
            try:
                if closing is not None:
                    closing.close()
            except OSError:
                pass
