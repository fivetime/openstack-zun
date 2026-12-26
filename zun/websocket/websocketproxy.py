#    Copyright 2017 ARM Holdings.
#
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

"""
Websocket proxy that is compatible with OpenStack Zun.
Leverages websockify.py by Joel Martin
"""

import errno
import select
import socket
import sys
import time

from oslo_log import log as logging
from oslo_utils import uuidutils
from urllib import parse as urlparse
import websocket
import websockify
from websockify import websockifyserver

from zun.common import consts
from zun.common import context
from zun.common import exception
from zun.common.i18n import _
import zun.conf
from zun.db import api as dbapi
from zun import monkey_patch
from zun import objects
from zun.websocket import channel
from zun.websocket import console_token
from zun.websocket import exec_stream
from zun.websocket import exec_token
from zun.websocket import log_follow
from zun.websocket import node
from zun.websocket import sizes
from zun.websocket.websocketclient import WebSocketClient

LOG = logging.getLogger(__name__)
CONF = zun.conf.CONF


# The remotecommand subprotocol that carries five channels. Anything older
# has no resize channel, which is the difference between a terminal and a
# window that never fits.
V4_CHANNEL_PROTOCOL = 'v4.channel.k8s.io'


#: How long a daemon is waited for to take a stream that follows output.
#: It answers once it has joined, and it does not join while the container
#: is being started, so this is longer than a start takes; the client is
#: kept waiting meanwhile, so it is not for ever.
FOLLOW_DIAL_SECONDS = 45


def _target_options(url):
    """How to speak to whatever is on the other end of this url.

    The runtime's streaming server offers a subprotocol and stays silent until
    one it knows is offered; a docker daemon knows nothing of that name and
    reads its client certificates from the docker configuration. Deciding by
    the url keeps both backends working from one proxy -- which matters
    because containers run on docker and capsules on CRI, side by side.
    """
    if url.startswith('http'):
        # The runtime: plain loopback, no client certificate to present.
        return {'subprotocols': [V4_CHANNEL_PROTOCOL]}
    return {'ca_file': CONF.docker.ca_file,
            'cert_file': CONF.docker.cert_file,
            'key_file': CONF.docker.key_file}


def _session_kind(query):
    if query.get('stream', [''])[0] == 'exec':
        return console_token.STREAM
    if query.get('exec_id', [''])[0]:
        return console_token.EXEC
    if query.get('stream', [''])[0] == 'logs':
        return console_token.LOGS
    return console_token.ATTACH


def _as_websocket_url(url):
    """Dial an http url as a websocket one.

    The runtime hands back http/https because that is what its streaming
    server serves on; the upgrade to a websocket happens in the request. A
    websocket client refuses the scheme outright, which is a confusing way to
    be told this.
    """
    if url.startswith('https'):
        return 'wss' + url[len('https'):]
    if url.startswith('http'):
        return 'ws' + url[len('http'):]
    return url


class Unframed(object):
    """A session of bytes with a runtime whose stream has channels.

    What `docker attach` to a container of its own is on a CRI node: the
    client types and reads bytes, as it does against a docker daemon,
    and the runtime wants each message on a channel. The terminal's size
    is set by a call of its own and found where that left it: see sizes.
    """

    def __init__(self, key, log_root, mark=None):
        self.key = key
        self.root = sizes.root(log_root)
        self.sent = None
        #: zun-compute's word that this session may ask the node for the
        #: size, where the proxy has no hands of its own to read it with.
        self.mark = mark
        self._there = None

    @staticmethod
    def to_runtime(data):
        return channel.frame(channel.STDIN, data) if data else None

    @staticmethod
    def from_runtime(data):
        if len(data) > 1 and data[0] in (channel.STDOUT, channel.STDERR):
            return data[1:]
        return None

    def sized(self):
        """The size as a frame for the runtime, if it is news."""
        now = self._left()
        if not now or now == self.sent:
            return None
        self.sent = now
        return sizes.frame(*now)

    def _left(self):
        if not self.mark:
            return sizes.read(self.root, self.key)
        if self._there is None:
            try:
                self._there = node.reach(
                    permit={'kind': 'size', 'uuid': self.key,
                            'mark': self.mark}, size_key=self.key)
            except node.Unreachable as e:
                LOG.warning('The size of a terminal cannot be read: %s', e)
                self._there = False
        return self._there.size() if self._there else None

    def close(self):
        if self._there:
            self._there.close()


#: What zun-compute puts after an attach address for the session's size.
_SIZE_MARK = '#size='


def size_mark_of(url):
    """(the address to dial, the mark that came with it or None)."""
    address, found, mark = url.partition(_SIZE_MARK)
    return address, (mark if found and mark else None)


def unframed_for(container, url, mark=None):
    """An Unframed for a container of its own on such a runtime, or None.

    A capsule's member is attached to by clients that speak the channels
    themselves, and a docker daemon's session is bytes already.
    """
    if (url.startswith('http')
            and container.container_type == consts.TYPE_CONTAINER):
        return Unframed(container.uuid, CONF.cri_log_root, mark=mark)
    return None


class ExecStreamWebSocket(websockifyserver.CompatibleWebSocket):
    """The client side of the upgrade, told what a streamed exec speaks.

    By the time it answers, the runtime has been dialled (see
    validate_connection), so the answer is what was negotiated there and not
    a guess: the X-Zun-Exec-Protocol header always, and the subprotocol too
    for a client that asks for the channel protocol by name, the way
    client-go does. Everything else is websockify's 'binary' as before.
    """

    def _stream(self):
        return getattr(self.request_handler, 'exec_stream', None)

    def select_subprotocol(self, protocols):
        stream = self._stream()
        if stream is not None:
            # The newest both sides speak. v5 only adds the close frame, so a
            # client asking for v4 is served by a v5 runtime as it asked; it
            # just never closes stdin.
            usable = channel.PROTOCOLS[
                channel.PROTOCOLS.index(stream.protocol):]
            for protocol in usable:
                for offered in protocols:
                    if offered.strip() == protocol:
                        return offered
        return super(ExecStreamWebSocket, self).select_subprotocol(protocols)

    def end_headers(self):
        stream = self._stream()
        if stream is not None:
            self.send_header('X-Zun-Exec-Protocol', stream.protocol)
        super(ExecStreamWebSocket, self).end_headers()


class ZunProxyRequestHandlerBase(object):
    def verify_origin_proto(self, access_url, origin_proto):
        if not access_url:
            detail = _("No access_url available."
                       "Cannot validate protocol")
            raise exception.ValidationError(detail=detail)
        expected_protos = [urlparse.urlparse(access_url).scheme]
        # NOTE: For serial consoles the expected protocol could be ws or
        # wss which correspond to http and https respectively in terms of
        # security.
        if 'ws' in expected_protos:
            expected_protos.append('http')
        if 'wss' in expected_protos:
            expected_protos.append('https')

        return origin_proto in expected_protos

    def _send_buffer(self, buff, target, send_all=False):
        size = len(buff)
        tosend = size
        already_sent = 0

        while tosend > 0:
            try:
                # i should be able to send a bytearray
                sent = target.send(buff[already_sent:])
                if sent == 0:
                    raise RuntimeError(_('socket connection broken'))

                already_sent += sent
                tosend -= sent

            except socket.error as e:
                # if full buffers then wait for them to drain and try again
                if e.errno in [errno.EAGAIN, errno.EWOULDBLOCK]:
                    if send_all:
                        continue
                    return buff[already_sent:]
                else:
                    raise exception.SocketException(str(e))
        return None

    def _handle_ins_outs(self, target, ins, outs):
        """Handle the select file ins and outs

        Handle the operation ins and outs from select
        """
        if self.request in outs:
            # Send queued target data to the client
            self._handed_on += sum(len(buf) for buf in self.cqueue)
            self.c_pend = self.send_frames(self.cqueue)
            self.cqueue = []

        if self.request in ins:
            # Receive client data, decode it, and queue for target
            bufs, closed = self.recv_frames()
            unframed = getattr(self, 'unframed', None)
            if unframed is not None:
                bufs = [framed for framed in map(unframed.to_runtime, bufs)
                        if framed is not None]
            self.tqueue.extend(bufs)
            if closed:
                self.msg(_("Client closed connection:"
                           "%(host)s:%(port)s") % {
                    'host': self.server.target_host,
                    'port': self.server.target_port})
                raise self.CClose(closed['code'], closed['reason'])

        if target in outs:
            while self.tqueue:
                payload = self.tqueue.pop(0)
                remaining = self._send_buffer(payload, target)
                if remaining is not None:
                    # A list: it has no appendleft.
                    self.tqueue.insert(0, remaining)
                    break

        if target in ins:
            # Receive target data, encode it and queue for client
            try:
                buf = target.recv()
            except websocket.WebSocketConnectionClosedException:
                # A daemon hangs up when the container exits, with no
                # close frame first. The same end as one that says so.
                buf = b''
            if len(buf) == 0:
                # What was read a turn ago is still queued when the end
                # is found in this one: the select this runs under names
                # one ready descriptor a call, and named this one before
                # the client's. Ended here without it, a container that
                # wrote a line and exited had said nothing.
                self._send_the_rest()
                self.msg(_("Client closed connection:"
                           "%(host)s:%(port)s") % {
                    'host': self.server.target_host,
                    'port': self.server.target_port})
                raise self.CClose(1000, "Target closed")
            if isinstance(buf, str):
                buf = buf.encode()
            self._read += len(buf)
            unframed = getattr(self, 'unframed', None)
            if unframed is not None:
                buf = unframed.from_runtime(buf)
                if buf is None:
                    return
            self.cqueue.append(buf)

    def do_websocket_proxy(self, target):
        """Proxy websocket link

        Proxy client WebSocket to normal target socket.
        """
        self.cqueue = []
        self.tqueue = []
        self.c_pend = 0
        self._read = self._handed_on = 0
        try:
            self._proxy(target)
        except BaseException as over:
            self._say_how_it_went(type(over).__name__)
            raise

    def _say_how_it_went(self, ended):
        """One line a session: what was read, and what of it was passed on.

        Output that a client says never came is looked for hop by hop,
        and this hop had nothing to show for a session but its having
        been open. The two numbers apart are bytes that stopped here.
        """
        LOG.info('session of %(of)s over (%(ended)s): %(read)d bytes read '
                 'from the runtime, %(on)d handed on, %(left)d left',
                 {'of': getattr(self, 'session_of', '-'), 'ended': ended,
                  'read': self._read, 'on': self._handed_on,
                  'left': (sum(len(buf) for buf in self.cqueue)
                           + (self.c_pend or 0))})

    def _proxy(self, target):
        rlist = [self.request, target]

        if self.server.heartbeat:
            now = time.time()
            self.heartbeat = now + self.server.heartbeat
        else:
            self.heartbeat = None

        while True:
            wlist = []

            unframed = getattr(self, 'unframed', None)
            if unframed is not None:
                size = unframed.sized()
                if size is not None:
                    self.tqueue.append(size)

            if self.heartbeat is not None:
                now = time.time()
                if now > self.heartbeat:
                    self.heartbeat = now + self.server.heartbeat
                    self.send_ping()

            if self.tqueue:
                wlist.append(target)
            if self.cqueue or self.c_pend:
                wlist.append(self.request)
            try:
                ins, outs, excepts = select.select(rlist, wlist, [], 1)
            except (select.error, OSError):
                exc = sys.exc_info()[1]
                if hasattr(exc, 'errno'):
                    err = exc.errno
                else:
                    err = exc[0]
                if err != errno.EINTR:
                    raise
                else:
                    continue

            if excepts:
                raise exception.SocketException()

            self._handle_ins_outs(target, ins, outs)

    def validate_connection(self):
        """Before the upgrade: the token is checked here, for every session.

        A token that opens nothing is an HTTP error with a reason the client
        can read, not a connection dropped after it was accepted. Signed
        tokens (console_token) are checked and, for a session kept in the
        database, used up here too, so that no connection is upgraded on one
        that was used before. A streamed exec (1.59) is also dialled here,
        so that what the runtime negotiated can be in the answer.
        """
        self.exec_stream = None
        self.session = None
        self.followed = None
        query = urlparse.parse_qs(urlparse.urlparse(self.path).query)
        kind = _session_kind(query)
        if kind != console_token.STREAM and not console_token.checking():
            # A bare token is checked against its row after the upgrade.
            if kind == console_token.LOGS:
                self._follow_on_a_bare_token(query)
            return super(ZunProxyRequestHandlerBase,
                         self).validate_connection()
        # The database and the runtime are reached from here, so the hub has
        # to be this child's own before they are (see new_websocket_client).
        ZunProxyRequestHandlerBase._own_hub()
        token = query.get('token', [''])[0]
        uuid = query.get('uuid', [''])[0]
        exec_id = query.get('exec_id', [''])[0]
        try:
            token = console_token.unwrap(kind, uuid, token, exec_id)
            if kind == console_token.STREAM:
                payload = exec_token.open_token(token)
                if payload.get('uuid') != uuid:
                    raise exception.InvalidWebsocketToken()
                self._verify_origin('%s?stream=exec' %
                                    CONF.websocket_proxy.base_url)
                self.exec_stream = exec_stream.open_stream(payload)
            else:
                # Before the token is used up: a client turned away for its
                # Origin keeps a token it can still come back with.
                self._verify_origin(CONF.websocket_proxy.base_url)
                self.session = (self._claim(kind, uuid, token, exec_id),
                                token)
                if kind == console_token.LOGS:
                    self.followed = (self._follow(self.session[0]),)
        except (exception.ZunException, exec_stream.StreamRefused) as e:
            exec_stream.refuse(self, e)
            # Answered: what is left is to end the connection, which this
            # is how websockify is told to do without logging a traceback.
            raise websockifyserver.WebSockifyServer.EClose(
                'refused a %s session: %s' % (kind, e))

    def _claim(self, kind, uuid, token, exec_id):
        """The container whose session `token` opens, its token used up.

        Read before the token is cleared, so that what is checked after the
        upgrade -- the token against the row -- is checked against what the
        row held when this connection came.
        """
        ctx = context.get_admin_context(all_projects=True)
        try:
            container = self._find_container(ctx, uuid)
        except exception.ContainerNotFound:
            raise exception.InvalidWebsocketToken()
        if kind == console_token.EXEC:
            held = [e.token for e in container.exec_instances
                    if e.exec_id == exec_id]
        elif kind == console_token.LOGS:
            held = console_token.held(container.logs_token)
        else:
            held = console_token.held(container.websocket_token)
        if token not in held or not dbapi.consume_console_token(
                ctx, container.uuid, kind, token, exec_id or None):
            raise exception.InvalidWebsocketToken()
        return container

    def _follow_on_a_bare_token(self, query):
        """Join the daemon's stream before the upgrade, keys or no keys.

        Only the dial is brought forward. A token the row does not hold,
        or a container that is not there, dials nothing and is refused
        where it always was, after the upgrade.
        """
        ZunProxyRequestHandlerBase._own_hub()
        token = query.get('token', [''])[0]
        uuid = query.get('uuid', [''])[0]
        ctx = context.get_admin_context(all_projects=True)
        try:
            container = self._find_container(ctx, uuid)
        except exception.ContainerNotFound:
            return
        if token not in console_token.held(container.logs_token):
            return
        try:
            self.followed = (self._follow(container),)
        except exception.ZunException as e:
            exec_stream.refuse(self, e)
            raise websockifyserver.WebSockifyServer.EClose(
                'refused a logs session: %s' % e)

    def _follow(self, container):
        """The daemon's stream of what `container` writes, already joined.

        Dialled before the client is answered, because the answer is what a
        client waits for before it starts the container, and a daemon does
        not replay: it carries what is written after it has taken this
        connection. It also takes none while a start is under way -- the
        start holds the container -- so one dialled after the answer was
        taken when the start let go, level with the first thing the
        container wrote, and a command that wrote a line and exited lost it
        about one time in fifty. None where the log is read from its file,
        which has everything in it whenever it is opened.
        """
        raw_url = container.logs_url
        if not raw_url or log_follow.parse(raw_url):
            return None
        client = WebSocketClient(host_url=_as_websocket_url(raw_url),
                                 escape="~", close_wait=0.5,
                                 **_target_options(raw_url))
        client.connect(timeout=FOLLOW_DIAL_SECONDS)
        return client

    @staticmethod
    def _own_hub():
        if not monkey_patch.concurrency_mode_threading():
            # Reopen the eventlet hub to make sure we don't share an epoll
            # fd with parent and/or siblings, which would be bad
            from eventlet import hubs
            hubs.use_hub()

    def new_websocket_client(self):
        """Called after a new WebSocket connection has been established."""
        stream = getattr(self, 'exec_stream', None)
        if isinstance(stream, exec_stream.ExecStream):
            # Dialled, and on its own hub, in validate_connection.
            stream.run(self)
            # Ended with a close frame, not a dropped connection, which a
            # client cannot tell from a failure.
            raise self.CClose(1000, 'exec ended')
        session = getattr(self, 'session', None)
        dialled = isinstance(getattr(self, 'followed', None), tuple)
        if not isinstance(session, tuple) and not dialled:
            # Not a second time where the daemon was dialled before the
            # upgrade: that connection lives on the hub it was dialled on.
            ZunProxyRequestHandlerBase._own_hub()

        # The zun expected behavior is to have token
        # passed to the method GET of the request
        parse = urlparse.urlparse(self.path)

        query = parse.query
        token = urlparse.parse_qs(query).get("token", [""]).pop()
        uuid = urlparse.parse_qs(query).get("uuid", [""]).pop()
        exec_id = urlparse.parse_qs(query).get("exec_id", [""]).pop()
        stream = urlparse.parse_qs(query).get("stream", [""]).pop()

        if isinstance(session, tuple):
            # Checked, used up, and on its own hub, in validate_connection.
            container, token = session
        else:
            ctx = context.get_admin_context(all_projects=True)
            container = self._find_container(ctx, uuid)

        if exec_id:
            self._new_exec_client(container, token, uuid, exec_id)
        elif stream == 'logs':
            self._new_logs_client(container, token, uuid)
        else:
            self._new_websocket_client(container, token, uuid)

    @staticmethod
    def _find_container(ctx, uuid):
        """Find the container this session belongs to, whatever kind it is.

        Each container class filters on its own type, so asking only the
        plain one finds nothing when the session is for a capsule's container
        -- which is every session a Kubernetes provider opens. The lookup is
        by identity; the type is the caller's business, not this one's.
        """
        by_uuid = uuidutils.is_uuid_like(uuid)
        for cls in (objects.Container, objects.CapsuleContainer,
                    objects.CapsuleInitContainer):
            try:
                if by_uuid:
                    return cls.get_by_uuid(ctx, uuid)
                return cls.get_by_name(ctx, uuid)
            except exception.ContainerNotFound:
                continue
        raise exception.ContainerNotFound(container=uuid)

    def _new_websocket_client(self, container, token, uuid):
        if token not in console_token.held(container.websocket_token):
            raise exception.InvalidWebsocketToken(token)

        access_url = '%s?token=%s&uuid=%s' % (CONF.websocket_proxy.base_url,
                                              token, uuid)

        self._verify_origin(access_url)

        if not container.websocket_url:
            raise exception.InvalidWebsocketUrl()

        # A runtime serving its own streams answers with an http url; a docker
        # daemon answers with a websocket one. Both arrive here, and only one
        # of them is something a websocket client will dial.
        raw_url, size_mark = size_mark_of(container.websocket_url)
        target_url = _as_websocket_url(raw_url)
        wscls = WebSocketClient(host_url=target_url, escape="~",
                                close_wait=0.5, **_target_options(raw_url))
        wscls.connect()
        self.target = wscls
        self.session_of = uuid
        self.unframed = unframed_for(container, raw_url, mark=size_mark)

        # Start proxying
        try:
            self.do_websocket_proxy(self.target.ws)
        except Exception:
            if self.target.ws:
                self.target.ws.close()
                self.vmsg(_("Websocket client or target closed"))
            raise
        finally:
            if self.unframed:
                self.unframed.close()

    def _new_logs_client(self, container, token, uuid):
        """Follow what the container writes from here on.

        Its own session rather than the attach one: being followed while
        somebody is attached is ordinary, and sharing a slot would mean
        whichever started second turned the other's token into a stranger's.
        """
        if token not in console_token.held(container.logs_token):
            raise exception.InvalidWebsocketToken(token)

        access_url = '%s?token=%s&uuid=%s&stream=logs' % (
            CONF.websocket_proxy.base_url, token, uuid)
        self._verify_origin(access_url)

        if not container.logs_url:
            raise exception.InvalidWebsocketUrl()

        followed = log_follow.parse(container.logs_url)
        if followed:
            self._follow_log_file(
                container, *followed[1:],
                permit=log_follow.permit_of(container.logs_url))
            return

        dialled = getattr(self, 'followed', None)
        if isinstance(dialled, tuple):
            client = dialled[0]
        else:
            # A bare token: nothing was read before the upgrade, so the
            # daemon is dialled only now (see _follow for what that costs).
            client = self._follow(container)
        self.target = client
        self.session_of = uuid
        try:
            self.do_websocket_proxy(client.ws)
        finally:
            if client.ws:
                client.ws.close()
            self.vmsg(_("Closed the logs stream"))

    #: Seconds between looks at whether the container still runs.
    _FOLLOW_STATE_INTERVAL = 1.0
    #: And between looks at its log.
    _FOLLOW_READ_INTERVAL = 0.2
    #: The states a container is in before it has run.
    _NOT_YET = (consts.CREATING, consts.CREATED)

    def _follow_log_file(self, container, offset, stdout, stderr,
                         permit=None):
        """Send what the container writes to its log, until it has stopped.

        A container that has not started is waited for: its client attaches
        first and starts it next. One that had stopped before this began
        has nothing more to say, and the session ends at once.
        """
        if permit:
            permit = {'uuid': container.uuid, 'offset': offset,
                      'stdout': int(stdout), 'stderr': int(stderr),
                      'mark': permit}
        try:
            follower = node.reach(uuid=container.uuid, permit=permit,
                                  offset=offset, stdout=stdout,
                                  stderr=stderr)
        except node.Unreachable as e:
            LOG.warning('No way to the log of %(uuid)s: %(err)s',
                        {'uuid': container.uuid, 'err': e})
            # Said, and not left to look like a container that is quiet.
            self.send_close(1011, 'the log could not be reached on its '
                                  'node')
            return
        ctx = context.get_admin_context(all_projects=True)
        waiting = container.status in self._NOT_YET
        looked = time.time()
        try:
            while True:
                wlist = [self.request] if self.send_parts else []
                ins, outs, _x = select.select(
                    [self.request], wlist, [], self._FOLLOW_READ_INTERVAL)
                if outs:
                    self.send_frames()
                if ins:
                    _frames, closed = self.recv_frames()
                    if closed:
                        self.vmsg(_("Client left the logs stream"))
                        return
                records = [text for _stream, text
                           in follower.read_records()]
                if records:
                    self.send_frames(records)
                if time.time() - looked < self._FOLLOW_STATE_INTERVAL:
                    continue
                looked = time.time()
                try:
                    status = self._find_container(
                        ctx, container.uuid).status
                except exception.ContainerNotFound:
                    status = None
                if status in self._NOT_YET and waiting:
                    continue
                waiting = False
                if status not in (consts.RUNNING, consts.PAUSED,
                                  consts.RESTARTING):
                    # What it wrote last may have reached the file after
                    # the read above.
                    time.sleep(self._FOLLOW_READ_INTERVAL)
                    records = [text for _stream, text
                               in follower.read_records()]
                    if records:
                        self.send_frames(records)
                    self._send_what_is_queued()
                    return
        finally:
            follower.close()
            self.vmsg(_("Closed the logs stream"))

    def _send_the_rest(self):
        """What the target gave before it ended, sent before that is said."""
        if self.cqueue or self.c_pend:
            self._handed_on += sum(len(buf) for buf in self.cqueue)
            self.c_pend = self.send_frames(self.cqueue)
            self.cqueue = []
        self._send_what_is_queued()

    def _send_what_is_queued(self, timeout=5):
        deadline = time.time() + timeout
        while self.send_parts and time.time() < deadline:
            select.select([], [self.request], [], 1)
            self.send_frames()

    def _new_exec_client(self, container, token, uuid, exec_id):
        exec_instance = None
        for e in container.exec_instances:
            if token == e.token and exec_id == e.exec_id:
                exec_instance = e

        if not exec_instance:
            raise exception.InvalidWebsocketToken(token)

        access_url = '%s?token=%s&uuid=%s' % (CONF.websocket_proxy.base_url,
                                              token, uuid)

        self._verify_origin(access_url)

        # The recorded url is the session itself: a runtime that serves its
        # own streams answered execute_create with one, on this node's
        # loopback. This process runs on that node for exactly that reason --
        # nothing off it can reach the address, which is what keeps an
        # unauthenticated streaming server unexposed while still reachable
        # through a proxy that checks a token.
        if not exec_instance.url:
            raise exception.InvalidWebsocketUrl()
        target_url = _as_websocket_url(exec_instance.url)

        # The runtime negotiates a subprotocol and stays silent until one it
        # knows is offered. v4 is what carries five channels -- stdin, stdout,
        # stderr, error and, the reason a terminal is usable at all, resize.
        client = WebSocketClient(host_url=target_url,
                                 **_target_options(exec_instance.url))
        client.connect()
        self.target = client
        try:
            self.do_websocket_proxy(client.ws)
        finally:
            if client.ws:
                client.ws.close()
            self.vmsg(_("%s: Closed target") % exec_instance.url)

    def _verify_origin(self, access_url):
        # Verify Origin
        expected_origin_hostname = self.headers.get('Host')
        if ':' in expected_origin_hostname:
            e = expected_origin_hostname
            if '[' in e and ']' in e:
                expected_origin_hostname = e.split(']')[0][1:]
            else:
                expected_origin_hostname = e.split(':')[0]
        expected_origin_hostnames = CONF.websocket_proxy.allowed_origins
        expected_origin_hostnames.append(expected_origin_hostname)
        origin_url = self.headers.get('Origin')

        # missing origin header indicates non-browser client which is OK
        if origin_url is not None:
            origin = urlparse.urlparse(origin_url)
            origin_hostname = origin.hostname
            origin_scheme = origin.scheme
            # If the console connection was forwarded by a proxy (example:
            # haproxy), the original protocol could be contained in the
            # X-Forwarded-Proto header instead of the Origin header. Prefer the
            # forwarded protocol if it is present.
            forwarded_proto = self.headers.get('X-Forwarded-Proto')
            if forwarded_proto is not None:
                origin_scheme = forwarded_proto
            if origin_hostname == '' or origin_scheme == '':
                detail = _("Origin header not valid.")
                raise exception.ValidationError(detail)
            if origin_hostname not in expected_origin_hostnames:
                detail = _("Origin header does not match this host.")
                raise exception.ValidationError(detail)
            if not self.verify_origin_proto(access_url, origin_scheme):
                detail = _("Origin header protocol does not match this host.")
                raise exception.ValidationError(detail)


class ZunProxyRequestHandler(ZunProxyRequestHandlerBase,
                             websockify.ProxyRequestHandler):
    SocketClass = ExecStreamWebSocket

    def __init__(self, *args, **kwargs):
        websockify.ProxyRequestHandler.__init__(self, *args, **kwargs)

    def socket(self, *args, **kwargs):
        return websockify.WebSocketServer.socket(*args, **kwargs)


class ZunWebSocketProxy(websockify.WebSocketProxy):
    @staticmethod
    def get_logger():
        return LOG
