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

"""What Zun asks Harbor about an image before a node pulls it."""

import hashlib
import json
from urllib import parse

from oslo_log import log as logging
import requests

from zun.common import exception
from zun.common.i18n import _
from zun.image import naming

LOG = logging.getLogger(__name__)

_INDEXES = ('application/vnd.oci.image.index.v1+json',
            'application/vnd.docker.distribution.manifest.list.v2+json')
_MANIFESTS = ('application/vnd.oci.image.manifest.v1+json',
              'application/vnd.docker.distribution.manifest.v2+json')
_MAX_BODY = 4 * 1024 * 1024
_TIMEOUT = (10, 90)


class LoginRefused(exception.ZunException):
    message = _('the image registry refused to log in')


class HarborClient(object):
    """Harbor, as one tenant's robot account sees it."""

    def __init__(self, url, username, password, verify=True):
        """url is Harbor's own, with its scheme and no path."""
        self._url = url.rstrip('/')
        self._auth = (username, password)
        self._verify = verify

    def _get(self, path, **kwargs):
        """GET a path of Harbor. Returns (status, body)."""
        try:
            # A redirect is not followed: Harbor has no reason to send one,
            # and the credential is for Harbor alone.
            with requests.get(self._url + path, verify=self._verify,
                              timeout=_TIMEOUT, stream=True,
                              allow_redirects=False, **kwargs) as response:
                body = b''
                for chunk in response.iter_content(65536):
                    body += chunk
                    if len(body) > _MAX_BODY:
                        raise exception.ZunException(
                            _('the image registry sent too large an answer'))
                return response.status_code, body
        except requests.RequestException as e:
            LOG.warning('Could not ask Harbor for %(path)s: %(err)s',
                        {'path': path, 'err': e})
            raise exception.ZunException(
                _('the image registry could not be reached')) from e

    @staticmethod
    def _json(body):
        try:
            value = json.loads(body)
        except ValueError:
            value = None
        if not isinstance(value, dict):
            raise exception.ZunException(
                _('the image registry sent an answer that is not valid'))
        return value

    @staticmethod
    def _refused(status, image):
        """The exception for an answer that is not the one asked for."""
        if status in (401, 403, 404):
            return exception.ImageNotFound(image=image)
        return exception.ZunException(
            _('the image registry answered with status %d') % status)

    def _token(self, repository):
        query = parse.urlencode({
            'service': 'harbor-registry',
            'scope': 'repository:%s:pull' % repository})
        status, body = self._get('/service/token?' + query, auth=self._auth)
        if status == 401:
            raise LoginRefused()
        if status != 200:
            raise exception.ZunException(
                _('the image registry answered with status %d') % status)
        return self._json(body).get('token') or ''

    def _manifest(self, repository, reference, name):
        status, body = self._get(
            '/v2/%s/manifests/%s' % (repository, reference),
            headers={'Authorization': 'Bearer ' + self._token(repository),
                     'Accept': ', '.join(_INDEXES + _MANIFESTS)})
        if status != 200:
            raise self._refused(status, name)
        return body

    def keep(self, repository, digest):
        """Have Harbor store an image it may only have passed on.

        A cache project stores a manifest once its layers have come through
        it. A node that has the layers already, from another tenant, asks
        for the manifest alone, and Harbor then waits for layers nobody
        fetches and stores nothing (measured 2026-12-17, docker): every blob
        is read through it here, and thrown away.
        """
        name = '%s@%s' % (repository.partition('/')[2], digest)
        manifest = self._json(self._manifest(repository, digest, name))
        try:
            blobs = [manifest['config']['digest']] + [
                layer['digest'] for layer in manifest['layers']]
        except (KeyError, TypeError):
            raise exception.ImageNotFound(image=name)
        token = self._token(repository)
        for blob in blobs:
            self._read_blob(repository, blob, token, name)

    def _read_blob(self, repository, blob, token, name):
        """Read a blob to its end and keep none of it."""
        try:
            with requests.get(
                    '%s/v2/%s/blobs/%s' % (self._url, repository, blob),
                    headers={'Authorization': 'Bearer ' + token},
                    verify=self._verify, timeout=_TIMEOUT, stream=True,
                    allow_redirects=False) as response:
                if response.status_code != 200:
                    raise self._refused(response.status_code, name)
                for _chunk in response.iter_content(1024 * 1024):
                    pass
        except requests.RequestException as e:
            LOG.warning('Could not read %(blob)s of %(repository)s from '
                        'Harbor: %(err)s',
                        {'blob': blob, 'repository': repository, 'err': e})
            raise exception.ZunException(
                _('the image registry could not be reached')) from e

    def size(self, repository, digest):
        """The bytes of an image's layers as Harbor sends them.

        As its manifest says. A runtime does not take a layer of another
        size than that.
        """
        name = '%s@%s' % (repository.partition('/')[2], digest)
        manifest = self._json(self._manifest(repository, digest, name))
        try:
            return sum(max(int(layer['size']), 0)
                       for layer in manifest['layers'])
        except (KeyError, TypeError, ValueError):
            raise exception.ImageNotFound(image=name)

    def platform_digest(self, repository, reference, architecture,
                        variant=None):
        """The digest of the manifest a node of an architecture runs.

        repository is the path in Harbor, its project included; reference a
        tag or a digest. ⚠️ Not the digest of an index: Harbor writes its own
        index, with the platforms that were pulled, so the upstream's cannot
        be pulled any more once the upstream is gone.
        """
        name = '%s:%s' % (repository.partition('/')[2], reference)
        body = self._manifest(repository, reference, name)
        manifest = self._json(body)
        if not isinstance(manifest.get('manifests'), list):
            if 'config' not in manifest:
                # Schema 1, which no runtime here takes.
                raise exception.ImageNotFound(image=name)
            return 'sha256:' + hashlib.sha256(body).hexdigest()
        return self._choose(manifest['manifests'], architecture, variant,
                            name)

    @staticmethod
    def _choose(entries, architecture, variant, name):
        found = []
        for entry in entries:
            platform = entry.get('platform') or {}
            if (platform.get('os') == 'linux' and
                    platform.get('architecture') == architecture and
                    naming.is_digest(entry.get('digest') or '')):
                found.append((platform.get('variant'), entry['digest']))
        if not found:
            raise exception.ImageNotFound(image=name)
        for has, digest in found:
            if has == variant:
                return digest
        return found[0][1]

    def is_cached(self, project, repository, digest):
        """Whether Harbor itself has a manifest. Never asks the upstream.

        ⚠️ Not a HEAD of /v2/: for what a cache project does not have, Harbor
        passes that on. The robot needs to read artifacts for this.
        """
        # Encoded twice, as Harbor wants a repository with slashes.
        encoded = parse.quote(parse.quote(repository, safe=''), safe='')
        status, _body = self._get(
            '/api/v2.0/projects/%s/repositories/%s/artifacts/%s' % (
                parse.quote(project, safe=''), encoded, digest),
            auth=self._auth)
        if status == 200:
            return True
        if status == 404:
            return False
        if status == 401:
            raise LoginRefused()
        raise exception.ZunException(
            _('the image registry answered with status %d') % status)
