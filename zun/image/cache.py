# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Pulling a tenant's images through its own project in Harbor.

Every tenant has a proxy cache project, which oci-omnirelay puts all upstream
registries behind, and a robot account that can read that project and the one
the tenant pushes to. Harbor decides what a tenant may have. ⚠️ That an image
is on the node never does: the node's image store is shared by all tenants.

So the pull policies are told apart by what Harbor has and by what the
tenant's name for the image stood for when it was last pulled:

Always        asks for the name, and records what it stands for now
IfNotPresent  asks for what was recorded, and for the name without a record
Never         only what was recorded, and only if Harbor has it by itself
              or was passing it on to this tenant minutes ago
"""

import collections
import contextlib
import functools
import hashlib
import os
import platform
import tempfile
import threading
import time
from urllib import parse

from keystoneauth1 import exceptions as ka_exception
from oslo_log import log as logging
from oslo_utils import timeutils
import requests

from zun.common import context as zun_context
from zun.common import exception
from zun.common import keystone
from zun.common import utils
import zun.conf
from zun.db import api as dbapi
from zun.image import harbor
from zun.image import naming
from zun import objects

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

# What a node's machine is called in an image's platform, and the variant
# that is meant by it.
_PLATFORMS = {'x86_64': ('amd64', None), 'aarch64': ('arm64', 'v8')}

# How long Harbor can take, in seconds, to store what it passed on: up to 200
# of waiting, and then the layers it was not asked for. An image pulled less
# than this ago is the tenant's even when Harbor does not have it yet.
_STORING = 900

Project = collections.namedtuple(
    'Project', 'host cache_project push_project username password')
# present: the tenant had it already, so that nothing was asked for its name.
# size: returns the bytes of its layers. Asks Harbor, so only who needs it.
Found = collections.namedtuple(
    'Found', 'ref host username password present size',
    defaults=(False, None))


class Controller(object):
    """The oci-omnirelay controller (its docs/controller-api.md)."""

    def __init__(self, url):
        self._url = url.rstrip('/')
        self._session = None
        self._projects = {}

    def _request(self, method, path, deadline, **kwargs):
        """Call it until it has an answer. Returns the response."""
        while True:
            if self._session is None:
                self._session = keystone.KeystoneClientV3(
                    zun_context.get_admin_context()).session
            retry_after = None
            try:
                response = self._session.request(
                    self._url + path, method, raise_exc=False,
                    authenticated=True, redirect=False,
                    verify=verify(),
                    timeout=30, **kwargs)
                status = response.status_code
                retry_after = response.headers.get('Retry-After')
            except ka_exception.ClientException as e:
                LOG.warning('Could not ask the image cache controller for '
                            '%(path)s: %(err)s', {'path': path, 'err': e})
                status = None
            if status not in (None, 202, 503):
                return response
            wait = 2
            if retry_after and retry_after.isdigit():
                wait = min(max(int(retry_after), 1), 10)
            if time.monotonic() + wait > deadline:
                raise exception.ImageServiceUnavailable()
            time.sleep(wait)

    @staticmethod
    def _failed(response):
        # ⚠️ The status only: a body can repeat what was sent.
        LOG.warning('The image cache controller answered with status %d',
                    response.status_code)
        return exception.ImageServiceUnavailable()

    def project(self, project_id, fresh=False):
        """The Harbor projects of a Keystone project, made if need be."""
        project, until = self._projects.get(project_id, (None, 0))
        if project and not fresh and time.monotonic() < until:
            return project
        started = time.monotonic()
        response = self._request('GET', '/v1/projects/' + project_id,
                                 started + CONF.image_cache.ready_timeout)
        if response.status_code != 200:
            raise self._failed(response)
        body = response.json()
        robot = body['robot']
        project = Project(body['harbor'], body['cache_project'],
                          body.get('push_project'), robot['username'],
                          robot['password'])
        self._projects[project_id] = (
            project, started + robot.get('cache_seconds', 0))
        return project

    def put_account(self, project_id, account_id, prefix, username, password):
        """Register a credential for what is under a prefix.

        Returns once the relay has it, or after a while.
        """
        path = '/v1/projects/%s' % project_id
        # Not ready_timeout: the project is there by now, and the pull goes
        # on without this.
        deadline = time.monotonic() + CONF.image_cache.sync_timeout
        response = self._request(
            'PUT', '%s/accounts/zun/%s' % (path, account_id), deadline,
            json={'prefix': prefix, 'username': username,
                  'password': password})
        if response.status_code != 200:
            raise self._failed(response)
        query = '?' + parse.urlencode(
            {'generation': response.json()['generation']})
        deadline = time.monotonic() + CONF.image_cache.sync_timeout
        while True:
            response = self._request('GET', path + '/sync' + query, deadline)
            if response.status_code != 200:
                raise self._failed(response)
            if response.json().get('synced'):
                return
            if time.monotonic() + 1 > deadline:
                LOG.info('The relay does not have the credential for '
                         '%(prefix)s of project %(project)s yet',
                         {'prefix': prefix, 'project': project_id})
                return
            time.sleep(1)

    def delete_accounts(self, project_id, id_prefix):
        """Take back the credentials whose ids start with id_prefix."""
        response = self._request(
            'DELETE', '/v1/projects/%s/accounts/zun?%s' % (
                project_id, parse.urlencode({'id_prefix': id_prefix})),
            time.monotonic() + CONF.image_cache.sync_timeout)
        # 404: the project is gone, and what it had with it.
        if response.status_code not in (200, 404):
            raise self._failed(response)


class ImageCache(object):

    def __init__(self, controller):
        self._controller = controller
        # (project, repository, digest) being seen stored, one reader each.
        self._keeping = set()
        self._keeping_lock = threading.Lock()
        machine = platform.machine()
        self._architecture, self._variant = _PLATFORMS.get(
            machine, (machine, None))

    @staticmethod
    def _client(project):
        return harbor.HarborClient(
            'https://' + project.host, project.username, project.password,
            verify=verify())

    @staticmethod
    def _repository(image, project, project_id, name):
        """The path in Harbor of an image. Raises ImageNotFound."""
        if image.host != project.host:
            return '%s/%s' % (project.cache_project, image.relay_path)
        owner, _slash, path = image.repository.partition('/')
        upstream = CONF.image_cache.former_cache_projects.get(owner)
        if upstream:
            return '%s/%s/%s' % (project.cache_project, upstream, path)
        former = [prefix + project_id
                  for prefix in CONF.image_cache.former_push_prefix if prefix]
        if owner in former and project.push_project:
            return '%s/%s' % (project.push_project, path)
        # Harbor refuses what is another tenant's by itself. Said here too,
        # for a project somebody made public by mistake.
        if owner not in (project.cache_project, project.push_project):
            raise exception.ImageNotFound(image=name)
        return image.repository

    def _register(self, project_id, image, registry):
        """Have the relay use a credential for one repository.

        ⚠️ For the repository and not for its registry: the containers of a
        project can name different credentials for the same registry, such as
        the deploy tokens of two repositories.
        """
        account_id = '%s.%s' % (
            registry.uuid,
            hashlib.sha256(str(image).encode()).hexdigest()[:16])
        try:
            self._controller.put_account(
                project_id, account_id, str(image), registry.username,
                registry.password or '')
        except exception.ZunException as e:
            # What is registered already, or cached, can still do.
            LOG.warning('Could not register credential %(registry)s for '
                        '%(image)s: %(err)s',
                        {'registry': registry.uuid, 'image': image,
                         'err': e})

    def forget(self, registry):
        """Take a registry's credential back from the relay.

        Raises when that did not work: the credential could still be used.
        """
        self._controller.delete_accounts(registry.project_id,
                                         registry.uuid + '.')

    @contextlib.contextmanager
    def locate(self, container, registry=None, name=None):
        """Find the image of a container, for a node to pull.

        Yields a Found. The image is recorded as pulled when the block ends
        without an exception. registry is the one whose credential the
        container named, if any. name is the image's, where container.image
        does not say all of it. Raises ImageNotFound.
        """
        name = name or container.image
        try:
            image, tag, digest = naming.parse_image(name)
        except exception.Invalid:
            raise exception.ImageNotFound(image=name)
        project_id = container.project_id
        project = self._controller.project(project_id)
        repository = self._repository(image, project, project_id, name)
        if registry is not None and image.host != project.host:
            self._register(project_id, image, registry)
        reference = digest or tag or 'latest'
        key = '%s%s%s' % (image, '@' if digest else ':', reference)
        try:
            found, present = self._find(project, container, repository,
                                        reference, key)
        except harbor.LoginRefused:
            # The robot's password was changed since it was last asked for.
            project = self._controller.project(project_id, fresh=True)
            found, present = self._find(project, container, repository,
                                        reference, key)
        yield Found('%s/%s@%s' % (project.host, repository, found),
                    project.host, project.username, project.password,
                    present,
                    functools.partial(self._client(project).size, repository,
                                      found))
        if self._policy(container) == 'never':
            return
        dbapi.set_image_digest(zun_context.get_admin_context(), project_id,
                               self._architecture, key, found)
        self._keep(project, repository, found)

    def credential(self, container):
        """The Project the container's images are pulled from."""
        return self._controller.project(container.project_id)

    @staticmethod
    def _policy(container):
        return (container.image_pull_policy or 'always').lower()

    def _keep(self, project, repository, digest):
        """See that the tenant's project gets what its node just pulled.

        Later and on a thread of its own: a pull that brought the layers
        through Harbor has it store them by itself, and the container does
        not wait for any of this.
        """
        owner, _slash, path = repository.partition('/')
        key = (owner, path, digest)
        try:
            if self._client(project).is_cached(owner, path, digest):
                return
        except exception.ZunException as e:
            # The node has the image, so the container can start.
            LOG.warning('Could not see whether Harbor stored %(repository)s'
                        '@%(digest)s: %(err)s',
                        {'repository': repository, 'digest': digest,
                         'err': e})
            return
        with self._keeping_lock:
            if key in self._keeping:
                return
            self._keeping.add(key)
        utils.spawn_worker(self._keep_later, project, repository, digest,
                           key)

    def _keep_later(self, project, repository, digest, key):
        owner, path, _digest = key
        try:
            time.sleep(CONF.image_cache.store_after)
            client = self._client(project)
            if client.is_cached(owner, path, digest):
                return
            client.keep(repository, digest)
            # Harbor stores it in the background, and only if the layers
            # came while it waited -- about two minutes from the manifest.
            for _check in range(_STORED_CHECKS):
                time.sleep(_STORED_EVERY)
                if client.is_cached(owner, path, digest):
                    LOG.info('Read %(repository)s@%(digest)s through Harbor, '
                             'which stored it',
                             {'repository': repository, 'digest': digest})
                    return
            LOG.warning('Read %(repository)s@%(digest)s through Harbor, but '
                        'it was not stored within %(seconds)d seconds; the '
                        'next pull of it tries again',
                        {'repository': repository, 'digest': digest,
                         'seconds': _STORED_CHECKS * _STORED_EVERY})
        except Exception as e:                          # noqa: BLE001
            # Tried again by the next pull of it.
            LOG.warning('Could not have Harbor store %(repository)s@'
                        '%(digest)s: %(err)s',
                        {'repository': repository, 'digest': digest,
                         'err': e})
        finally:
            with self._keeping_lock:
                self._keeping.discard(key)

    def _find(self, project, container, repository, reference, key):
        """The digest of the manifest to run, and whether it was present."""
        client = self._client(project)
        policy = self._policy(container)
        if policy != 'always':
            recorded, pulled_at = dbapi.get_image_digest(
                zun_context.get_admin_context(), container.project_id,
                self._architecture, key)
            if policy == 'never':
                owner, _slash, path = repository.partition('/')
                if not recorded or not (
                        client.is_cached(owner, path, recorded) or
                        not timeutils.is_older_than(pulled_at, _STORING)):
                    raise exception.ImageNotFound(image=container.image)
                return recorded, True
            if recorded:
                try:
                    return client.platform_digest(
                        repository, recorded, self._architecture,
                        self._variant), True
                except exception.ImageNotFound:
                    LOG.info('%(image)s is gone as %(digest)s, and is '
                             'pulled by its name again',
                             {'image': key, 'digest': recorded})
        return client.platform_digest(
            repository, reference, self._architecture, self._variant), False


def registry_of(container, name=None):
    """The registry whose credential a container's image needs, or None.

    Read from the database each time: a password changed since the last
    pull counts from the next. Only for the host it belongs to, as
    kubelet does; for any other the pull is anonymous.
    """
    registry_id = getattr(container, 'registry_id', None)
    if not registry_id:
        return None
    # Found by id when the container was created, in its own project.
    # The context here can be a sweep's, which has none.
    registry = objects.Registry.get_by_id(
        zun_context.get_admin_context(all_projects=True), registry_id)
    if not registry.username:
        return None
    host = utils.registry_host(registry.domain)
    if host != utils.image_registry_host(name or container.image):
        LOG.warning('Pulling the image of %(uuid)s anonymously: its '
                    'credential is for another registry, %(host)s',
                    {'uuid': container.uuid, 'host': host})
        return None
    return registry


#: How long, after an image was read through Harbor, it is looked for in
#: the tenant's project: Harbor itself waits about two minutes.
_STORED_CHECKS = 18
_STORED_EVERY = 10

_cache = None
_lock = threading.Lock()


_bundles = {}
_bundles_lock = threading.Lock()


def verify():
    """What to verify the controller and Harbor with, as requests takes it.

    ``cafile`` is trusted besides the CAs requests trusts anyway, not instead
    of them: the controller can have a certificate of an internal CA while
    Harbor has a public one. Made again when the file changes.
    """
    path = CONF.image_cache.cafile
    if not path:
        return True
    try:
        stat = os.stat(path)
    except OSError:
        # requests names what is wrong with it.
        return path
    system = (os.environ.get('REQUESTS_CA_BUNDLE') or
              os.environ.get('CURL_CA_BUNDLE') or requests.certs.where())
    key = (path, stat.st_mtime_ns, stat.st_size, system)
    with _bundles_lock:
        if key not in _bundles:
            texts = []
            for name in (system, path):
                with open(name) as f:
                    texts.append(f.read().rstrip('\n') + '\n')
            with tempfile.NamedTemporaryFile(
                    'w', prefix='zun-image-cache-ca-', suffix='.pem',
                    delete=False) as f:
                f.write(''.join(texts))
            for old in _bundles.values():
                try:
                    os.unlink(old)
                except OSError:
                    pass
            _bundles.clear()
            _bundles[key] = f.name
        return _bundles[key]


def for_container(container):
    """The ImageCache for a container's image, or None to pull it as named.

    A capsule's members always go through the cache when there is one; a
    container of the Container API only while ``containers`` is on.
    """
    # ⚠️ getattr: the Container API never sets capsule_id, and an object
    # field that was never set raises when read.
    if (not getattr(container, 'capsule_id', None) and
            not CONF.image_cache.containers):
        return None
    return get()


def get():
    """The process's ImageCache, or None when there is no controller."""
    global _cache
    url = CONF.image_cache.controller_url
    if not url:
        return None
    with _lock:
        if _cache is None:
            _cache = ImageCache(Controller(url))
        return _cache
