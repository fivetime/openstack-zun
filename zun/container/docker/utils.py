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

import contextlib
import socket
import struct
import sys
import tarfile
import time

import docker
from docker import auth
from docker import errors
from oslo_serialization import jsonutils
from oslo_utils import encodeutils

from zun.common import consts
from zun.common import exception
from zun.common.i18n import _
from zun.common import utils
import zun.conf
from zun.container import exec_output
from zun.container import pieces
from zun.image import guard as image_guard


CONF = zun.conf.CONF


def start_exec(docker, exec_id, tty=False):
    """Start an exec and take its connection over: (sock, head).

    exec_start(socket=True) hands back the socket under the HTTP response,
    but the response read its headers through a buffered reader, and that
    read takes whatever the socket already holds -- up to
    io.DEFAULT_BUFFER_SIZE, 128 KiB from Python 3.14 -- which can be the
    start of the command's output when the command is quick to write it.
    Read from the socket, those bytes are gone. `head` is them: the stream
    starts with it.
    """
    response = docker._post_json(
        docker._url('/exec/{0}/start', exec_id),
        headers={'Connection': 'Upgrade', 'Upgrade': 'tcp'},
        data={'Tty': bool(tty), 'Detach': False}, stream=True)
    return _taken_over(docker, response)


def pull(docker, repo, tag, auth_config=None):
    """Pull an image, in a way the node can stop when its disk fills up.

    docker-py's own pull() reads the answer to its end and has nothing to
    stop it by. docker stops a pull when who asked for it hangs up. An
    error that comes after the first line of the answer is in the answer,
    and raised here; docker-py passes over it.
    """
    headers = {}
    if auth_config:
        headers['X-Registry-Auth'] = auth.encode_header(auth_config)
    response = docker._post(
        docker._url('/images/create'), headers=headers, stream=True,
        params={'fromImage': repo, 'tag': tag})
    docker._raise_for_status(response)
    sock = docker._get_raw_response_socket(response)
    # SocketIO over a unix or plain TCP socket; the socket itself for TLS
    raw = getattr(sock, '_sock', sock)
    with image_guard.stopped_by(lambda: raw.shutdown(socket.SHUT_RDWR)):
        for line in docker._stream_helper(response, decode=True):
            if isinstance(line, dict) and line.get('error'):
                raise errors.APIError(line['error'])


#: The streams the daemon numbers its frames by.
_FRAME_STREAMS = {1: pieces.STDOUT, 2: pieces.STDERR}


def logs_apart(docker, container_id, timestamps, tail, since):
    """What a container wrote, each piece with the stream it wrote it to.

    [[stream, data], ...] in the order written. The daemon frames what a
    container without a terminal writes -- which stream, how long -- and
    its client's `logs` takes the frames off and hands back one text. A
    terminal has one stream, and what it carried is all standard output.
    """
    params = {'stdout': 1, 'stderr': 1, 'follow': 0,
              'timestamps': 1 if timestamps else 0, 'tail': tail}
    if since is not None:
        params['since'] = since
    response = docker._get(docker._url('/containers/{0}/logs', container_id),
                           params=params)
    docker._raise_for_status(response)
    body = response.content
    if docker._check_is_tty(container_id):
        return pieces.gathered([(pieces.STDOUT, body)])
    return pieces.gathered(_frames_of(body))


def _frames_of(body):
    at = 0
    while at + 8 <= len(body):
        stream, length = struct.unpack_from('>BxxxL', body, at)
        at += 8
        # One cut short is given as far as it goes.
        yield (_FRAME_STREAMS.get(stream, pieces.STDOUT),
               body[at:at + length])
        at += length


def start_attach(docker, container_id, logs=False):
    """Attach to a container and take the connection over: (sock, head).

    The daemon's own stream and not its websocket: on this one the input
    can be shut and the output still read, which is how `docker run -i`
    of a pipe tells the command its input has ended. With `logs`, what
    the container has written so far comes first.
    """
    response = docker._post(
        docker._url('/containers/{0}/attach', container_id),
        headers={'Connection': 'Upgrade', 'Upgrade': 'tcp'},
        params={'stream': 1, 'stdin': 1, 'stdout': 1, 'stderr': 1,
                'logs': 1 if logs else 0},
        stream=True)
    docker._raise_for_status(response)
    return _taken_over(docker, response)


def _taken_over(docker, response):
    sock = docker._get_raw_response_socket(response)
    raw = getattr(sock, '_sock', sock)
    try:
        reader = response.raw._fp.fp
    except AttributeError:
        return sock, b''
    # What the reader holds and nothing more: with the socket not
    # blocking, an empty buffer is not filled by waiting on it.
    timeout = raw.gettimeout()
    raw.setblocking(False)
    try:
        head = reader.peek() or b''
    except (OSError, ValueError):
        head = b''
    finally:
        raw.settimeout(timeout)
    return sock, head


def read_exec_output(sock, timeout, limit=None, head=b''):
    """What a non-tty exec writes, or socket.timeout after `timeout` seconds.

    `sock` is what exec_start(socket=True) hands back: docker's multiplexed
    stream, frames of an 8-byte header (stream id, three bytes of padding,
    payload length) and a payload. Returns an ExecOutput holding stdout and
    stderr, each up to `limit` bytes ([compute] exec_output_limit when not
    given), and the order they were written in.

    The stream is taken apart as it arrives, so what is held at any moment
    is what is kept plus less than one header: a command that writes
    gigabytes is read to its end -- it finishes, and its exit code is real
    -- and the rest is dropped as it comes in.

    docker-py cannot give up on its own: before each recv it polls the
    socket with no timeout at all, so a command that keeps quiet holds
    the caller for as long as the command lives. Under eventlet a
    Timeout used to interrupt that; on native threads nothing can, so
    the deadline is kept here, as a timeout on every recv of whatever
    time is left.
    """
    output = exec_output.ExecOutput(limit)
    # SocketIO over a unix or plain TCP socket; the socket itself for TLS
    raw = getattr(sock, '_sock', sock)
    deadline = time.monotonic() + timeout
    header = b''
    stream_id = None
    left = 0    # payload bytes of the current frame still to come
    try:
        while True:
            if head:
                # Read already, see start_exec.
                data, head = head, b''
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout(
                        'exec did not finish in %ss' % timeout)
                raw.settimeout(remaining)
                data = raw.recv(65536)
                if not data:
                    break
            offset = 0
            while offset < len(data):
                if left:
                    chunk = data[offset:offset + left]
                    output.feed(stream_id, chunk)
                    left -= len(chunk)
                    offset += len(chunk)
                    continue
                need = 8 - len(header)
                header += data[offset:offset + need]
                offset += need
                if len(header) == 8:
                    stream_id, left = struct.unpack('>BxxxL', header)
                    header = b''
    finally:
        # Hang up for good: the response object still holds the socket,
        # and a plain close() leaves it open while anything does.
        try:
            raw.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        raw.close()
    return output


@contextlib.contextmanager
def docker_client():
    client_kwargs = dict()
    if not CONF.docker.api_insecure:
        client_kwargs['ca_cert'] = CONF.docker.ca_file
        client_kwargs['client_key'] = CONF.docker.key_file
        client_kwargs['client_cert'] = CONF.docker.cert_file

    try:
        yield DockerHTTPClient(
            CONF.docker.api_url,
            CONF.docker.docker_remote_api_version,
            CONF.docker.default_timeout,
            **client_kwargs
        )
    except errors.APIError as e:
        desired_exc = exception.DockerError(error_msg=str(e))
        utils.reraise(type(desired_exc), desired_exc, sys.exc_info()[2])


class DockerHTTPClient(docker.APIClient):
    def __init__(self, url=CONF.docker.api_url,
                 ver=CONF.docker.docker_remote_api_version,
                 timeout=CONF.docker.default_timeout,
                 ca_cert=None,
                 client_key=None,
                 client_cert=None):

        if ca_cert and client_key and client_cert:
            ssl_config = docker.tls.TLSConfig(
                client_cert=(client_cert, client_key),
                verify=ca_cert
            )
        else:
            ssl_config = False

        super(DockerHTTPClient, self).__init__(
            base_url=url,
            version=ver,
            timeout=timeout,
            tls=ssl_config
        )

    def list_containers(self):
        return self.containers(all=True, filters={'name': consts.NAME_PREFIX})

    def read_tar_image(self, image):
        image_path = image['path']
        with tarfile.open(image_path, 'r') as fil:
            fest = fil.extractfile('manifest.json')
            data = fest.read()
            data = jsonutils.loads(encodeutils.safe_decode(data))
            repo_tags = data[0]['RepoTags']
            if repo_tags:
                repo, tag = repo_tags[0].split(":")
                image['repo'], image['tag'] = repo, tag
            else:
                image_uuid = data[0]['Config'].split('.')[0]
                image['repo'], image['tag'] = image_uuid, ''

    def exec_resize(self, exec_id, height=None, width=None):
        # NOTE(hongbin): This is a temporary work-around for a docker issue
        # See: https://github.com/moby/moby/issues/35561
        try:
            super(DockerHTTPClient, self).exec_resize(
                exec_id, height=height, width=width)
        except errors.APIError as e:
            if "process not found for container" in str(e):
                raise exception.Invalid(_(
                    "no such exec instance: %s") % str(e))
            raise
