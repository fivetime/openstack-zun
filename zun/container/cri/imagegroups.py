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

"""The numbers an image gives its groups.

docker takes `--group-add audio` and looks the name up in the image's
/etc/group as the container starts. The runtime interface takes numbers
alone, so the name is looked up here.

In the layers as the registry gave them -- archives in containerd's
content store -- and not in what they were unpacked to: that is
directories under one snapshotter and a filesystem in a file under
another (erofs, which the Kata runtimes use), and reading either is
root on the node opening a path of the tenant's making. An archive is
read as data: nothing is mounted, nothing followed. An image that keeps
the file behind a link is told its groups have to be given by number.
"""

import tarfile

from zun.common import exception
from zun.common.i18n import _

#: /etc/group of a large distribution is a few kilobytes.
LARGEST = 1024 * 1024

_GONE = ('.wh.etc', '.wh..wh..opq', 'etc/.wh.group', 'etc/.wh..wh..opq')


class NotInTheImage(exception.ZunException):
    """As docker says it, which is what the tenant's reason is chosen by."""
    message = _('unable to find group %(group)s: no matching entries in '
                'group file')

    def __init__(self, group):
        super().__init__(group=group)


class CannotBeRead(exception.Invalid):
    message = _('A supplementary group has to be given by number here, not '
                'by name: the group file of this image cannot be read on '
                'this host (%(why)s).')

    def __init__(self, why):
        super().__init__(why=why)
        self.why = why


class _Pieces(object):
    """What arrives a piece at a time, as the file an archive is read of."""

    def __init__(self, pieces):
        self._pieces = iter(pieces)
        self._held = b''

    def read(self, size=-1):
        while size < 0 or len(self._held) < size:
            piece = next(self._pieces, None)
            if piece is None:
                break
            self._held += piece
        if size < 0:
            size = len(self._held)
        given, self._held = self._held[:size], self._held[size:]
        return given


def _mode(media_type):
    if media_type.endswith('+gzip') or media_type.endswith('.gzip'):
        return 'r|gz'
    if media_type.endswith('+zstd'):
        return 'r|zst'
    if media_type.endswith('.tar'):
        return 'r|'
    raise CannotBeRead('a layer is kept as %s' % media_type)


def in_layer(pieces, media_type):
    """(text, go on below): the file as one layer has it.

    text is None when the layer has none; go on below is False when the
    layer says there is none beneath it either.
    """
    below = True
    try:
        archive = tarfile.open(fileobj=_Pieces(pieces),
                               mode=_mode(media_type))
    except (tarfile.TarError, ValueError, EOFError, OSError) as e:
        raise CannotBeRead('a layer is no archive: %s' % e)
    try:
        for member in archive:
            name = member.name
            while name.startswith(('./', '/')):
                name = name[2:] if name.startswith('./') else name[1:]
            if name in _GONE:
                below = False
            elif name == 'etc' and not member.isdir():
                raise CannotBeRead('/etc is not a directory of its own')
            elif name == 'etc/group':
                if not member.isreg():
                    raise CannotBeRead('/etc/group is not a file of its own')
                if member.size > LARGEST:
                    raise CannotBeRead('/etc/group is too large')
                data = archive.extractfile(member).read(LARGEST)
                return data.decode('utf-8', 'replace'), False
    except (tarfile.TarError, EOFError, OSError) as e:
        raise CannotBeRead('a layer is no archive: %s' % e)
    finally:
        archive.close()
    return None, below


def of_layers(layers):
    """The group file of an image, from (pieces, media type) of each layer.

    The topmost first; the ones beneath are asked for only when it has
    not the file. '' for an image that has none.
    """
    for pieces, media_type in layers:
        text, below = in_layer(pieces, media_type)
        if text is not None:
            return text
        if not below:
            break
    return ''


def parse(text):
    """{name: number} of a group file, the first of a name counting."""
    numbers = {}
    for line in text.splitlines():
        fields = line.split(':')
        if len(fields) < 3 or line.startswith('#'):
            continue
        if fields[2].isdigit() and fields[0] not in numbers:
            numbers[fields[0]] = int(fields[2])
    return numbers


def gids(numbers, names):
    """The numbers of these names; NotInTheImage for the first it has not."""
    found = []
    for name in names:
        if name not in numbers:
            raise NotInTheImage(name)
        found.append(numbers[name])
    return found
