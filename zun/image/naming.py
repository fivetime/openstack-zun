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

"""Names of images pulled through a tenant's cache project in Harbor.

A tenant writes 'ghcr.io/org/app:1'. The node pulls
'<harbor>/cache-<project>/ghcr.io/org/app:1', which Harbor gets from the
upstream registry through oci-omnirelay. The rules are that project's
package naming, and tests/unit/image/naming_vectors.json is its
naming/testdata/vectors.json: every implementation passes the same vectors.
"""

import collections
import re

from zun.common import exception

DOCKER_HUB = 'docker.io'
_DOCKER_HUB_NAMES = (DOCKER_HUB, 'index.docker.io', 'registry-1.docker.io')

# ⚠️ Used with fullmatch only: '$' also matches before a trailing newline.
_PATH_COMPONENT = re.compile(r'[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*')
_TAG = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}')
_DIGEST = re.compile(
    r'[a-z0-9]+(?:[.+_-][a-z0-9]+)*:[A-Za-z0-9=_-]+')
_HOST_LABEL = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?')
_PORT = re.compile(r'[1-9][0-9]{0,4}')
_HEX64 = re.compile(r'[a-f0-9]{64}')
_IMAGE_ID = re.compile(r'(?:sha256:)?[a-f0-9]{64}')


class Image(collections.namedtuple('Image', 'host repository')):
    """A repository of an upstream registry."""

    def __str__(self):
        return '%s/%s' % self

    @property
    def relay_path(self):
        """The path it has in a cache project."""
        return '%s/%s' % (self.host.replace(':', '_', 1), self.repository)


def _invalid(name):
    return exception.Invalid('%r is not a valid image name' % (name,))


def is_digest(value):
    return bool(_DIGEST.fullmatch(value))


def _decode_host(encoded):
    """'example.com_5000' as 'example.com:5000'. Raises Invalid."""
    host, underscore, port = encoded.rpartition('_')
    if not underscore:
        host = encoded
    elif not _PORT.fullmatch(port) or int(port) > 65535:
        raise _invalid(encoded)
    labels = host.split('.')
    if (len(labels) < 2 or len(host) > 253 or
            not all(_HOST_LABEL.fullmatch(label) for label in labels)):
        raise _invalid(encoded)
    return '%s:%s' % (host, port) if underscore else host


def _written_host(host):
    """Check a host as people write it, with a colon before its port."""
    if '_' in host:
        raise _invalid(host)
    return _decode_host(host.replace(':', '_', 1))


def _canonical(host, repository):
    if host in _DOCKER_HUB_NAMES:
        host = DOCKER_HUB
        if repository and '/' not in repository:
            repository = 'library/' + repository
    image = Image(host, repository)
    if (not all(_PATH_COMPONENT.fullmatch(part)
                for part in repository.split('/')) or len(str(image)) > 255):
        raise _invalid(str(image))
    return image


def parse_relay_path(path):
    """The Image a path in a cache project stands for. Raises Invalid."""
    head, slash, rest = path.partition('/')
    if not slash:
        raise _invalid(path)
    return _canonical(_decode_host(head), rest)


def parse_image(ref):
    """Return (Image, tag, digest) of a reference. Raises Invalid.

    tag and digest are '' when not written. The digest is what counts when
    both are.
    """
    # ⚠️ An image ID names what is on the node, whoever pulled it.
    if _IMAGE_ID.fullmatch(ref):
        raise _invalid(ref)
    name, at, digest = ref.partition('@')
    if at and not is_digest(digest):
        raise _invalid(ref)
    tag = ''
    if name.rfind(':') > name.rfind('/'):
        name, _colon, tag = name.rpartition(':')
        if not _TAG.fullmatch(tag):
            raise _invalid(ref)
    if _HEX64.fullmatch(name):
        raise _invalid(ref)
    host, repository = DOCKER_HUB, name
    head, slash, rest = name.partition('/')
    if slash and ('.' in head or ':' in head or head == 'localhost'):
        host, repository = _written_host(head), rest
    return _canonical(host, repository), tag, digest


def _with_ref(name, tag, digest):
    return name + (':' + tag if tag else '') + ('@' + digest if digest else '')


def rewrite(ref, registry, project):
    """The reference a node pulls ref by.

    One that is on registry already is returned as it is, whichever project
    it names: whether the tenant may pull it is for Harbor to say.
    """
    image, tag, digest = parse_image(ref)
    if image.host == registry:
        return ref
    return _with_ref('%s/%s/%s' % (registry, project, image.relay_path),
                     tag, digest)


def restore(ref, registry, project):
    """The inverse of rewrite, in canonical form."""
    prefix = '%s/%s/' % (registry, project)
    if not ref.startswith(prefix):
        return ref
    image, tag, digest = parse_image(ref)
    return _with_ref(str(parse_relay_path(str(image)[len(prefix):])),
                     tag, digest)


def normalize_prefix(prefix):
    """What an account is for, as '<host>[/<path>]'. Raises Invalid.

    Takes the forms found in docker's config.json and in pull secrets, such
    as 'https://index.docker.io/v1/'.
    """
    name = prefix.removeprefix('https://').removeprefix('http://')
    host, _slash, path = name.removesuffix('/').partition('/')
    host = _written_host(host)
    if host in _DOCKER_HUB_NAMES and path in ('v1', 'v2'):
        path = ''
    if not path:
        return DOCKER_HUB if host in _DOCKER_HUB_NAMES else host
    return str(_canonical(host, path))


def match_prefix(prefixes, image):
    """The index of the longest of prefixes that image is under, or -1."""
    best = -1
    for i, prefix in enumerate(prefixes):
        if (image == prefix or image.startswith(prefix + '/')) and (
                best < 0 or len(prefix) > len(prefixes[best])):
            best = i
    return best
