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

"""`--group-add audio`: a group by its name, as docker takes it.

The runtime interface takes numbers alone, and it was refused. docker
looks the name up in the image's /etc/group; so is it here, in the
layers of the image as the registry gave them.
"""

import gzip
import io
import tarfile
from unittest import mock

from zun.common import exception
from zun.compute import reasons
from zun.container.cri import commit as cri_commit
from zun.container.cri import commit_cli
from zun.container.cri import driver as cri_driver
from zun.container.cri import imagegroups
from zun.criapi import api_pb2
from zun.tests import base

GZIP = 'application/vnd.oci.image.layer.v1.tar+gzip'
GROUPS = 'root:x:0:\naudio:x:29:pulse\n# a comment\nbroken\nvideo:x:44:\n'


def _layer(files=(), links=(), gone=(), others=(), packed=True):
    """A layer, in the pieces the content store hands it out in."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode='w') as archive:
        for name, text in files:
            data = text.encode()
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        for name, target in links:
            member = tarfile.TarInfo(name)
            member.type = tarfile.SYMTYPE
            member.linkname = target
            archive.addfile(member)
        for name in gone:
            archive.addfile(tarfile.TarInfo(name))
        for name, kind in others:
            member = tarfile.TarInfo(name)
            member.type = kind
            archive.addfile(member)
    data = out.getvalue()
    if packed:
        data = gzip.compress(data)
    return [data[i:i + 100] for i in range(0, len(data), 100)]


BASE = _layer(files=[('etc/passwd', 'root:x:0:0::/:/bin/sh\n'),
                     ('./etc/group', GROUPS)])


def _file(*layers):
    return imagegroups.of_layers((layer, GZIP) for layer in layers)


class TestReadingTheImage(base.TestCase):

    def test_names_become_the_numbers_the_image_gives_them(self):
        numbers = imagegroups.parse(_file(BASE))
        self.assertEqual({'root': 0, 'audio': 29, 'video': 44}, numbers)
        self.assertEqual([29, 44], imagegroups.gids(numbers,
                                                    ['audio', 'video']))

    def test_the_layer_on_top_is_the_one_that_counts(self):
        top = _layer(files=[('etc/group', 'audio:x:63:\n')])
        self.assertEqual({'audio': 63}, imagegroups.parse(_file(top, BASE)))

    def test_layers_beneath_are_read_only_for_want_of_it(self):
        beneath = mock.MagicMock()
        top = _layer(files=[('etc/group', 'audio:x:63:\n')])
        imagegroups.of_layers(iter([(top, GZIP), (beneath, GZIP)]))
        beneath.__iter__.assert_not_called()

        other = _layer(files=[('usr/bin/tool', 'x')])
        self.assertEqual(GROUPS, _file(other, BASE))

    def test_a_file_a_layer_took_away_is_not_found_beneath_it(self):
        for name in ('etc/.wh.group', '.wh.etc', 'etc/.wh..wh..opq'):
            self.assertEqual('', _file(_layer(gone=[name]), BASE))

    def test_a_name_the_image_has_not_is_said_as_docker_says_it(self):
        error = self.assertRaises(imagegroups.NotInTheImage,
                                  imagegroups.gids, {'audio': 29},
                                  ['audio', 'nosuch'])
        self.assertIn('unable to find group nosuch', str(error))
        self.assertEqual(reasons.GROUP_NOT_FOUND,
                         reasons.for_tenant(error, None))

    def test_an_image_without_the_file_has_no_group_by_name(self):
        self.assertEqual({}, imagegroups.parse(
            _file(_layer(files=[('bin/sh', 'x')]))))

    def test_a_link_is_not_followed(self):
        """Where it leads is the tenant's to say, and this runs as root."""
        self.assertRaises(
            imagegroups.CannotBeRead, _file,
            _layer(links=[('etc/group', '/proc/1/environ')]), BASE)
        self.assertRaises(
            imagegroups.CannotBeRead, _file,
            _layer(links=[('etc', '/var/lib/zun')]), BASE)

    def test_what_is_no_file_is_not_read(self):
        self.assertRaises(
            imagegroups.CannotBeRead, _file,
            _layer(others=[('etc/group', tarfile.FIFOTYPE)]), BASE)

    def test_a_file_too_large_is_not_read(self):
        self.assertRaises(
            imagegroups.CannotBeRead, _file,
            _layer(files=[('etc/group', 'x' * (imagegroups.LARGEST + 1))]))

    def test_what_is_no_archive_is_said_and_not_raised_as_itself(self):
        self.assertRaises(imagegroups.CannotBeRead, _file, [b'not gzip'])
        self.assertRaises(imagegroups.CannotBeRead, imagegroups.of_layers,
                          [(BASE, 'application/x-something-else')])

    def test_a_layer_not_packed_is_read_too(self):
        plain = _layer(files=[('etc/group', GROUPS)], packed=False)
        self.assertEqual(GROUPS, imagegroups.of_layers(
            [(plain, 'application/vnd.oci.image.layer.v1.tar')]))


class TestTheHelperProcess(base.TestCase):
    """The content store is read where nothing is patched (commit_cli)."""

    def setUp(self):
        super().setUp()
        self.committer = cri_commit.Committer(mock.Mock(), 'erofs', ())
        self.manifest = {'layers': [
            {'digest': 'sha256:base', 'mediaType': GZIP},
            {'digest': 'sha256:top', 'mediaType': GZIP}]}
        p = mock.patch.object(
            self.committer, 'base_manifest',
            return_value=('type', self.manifest, 'sha256:manifest'))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(self.committer, '_has', return_value=True)
        self.has = p.start()
        self.addCleanup(p.stop)
        self.blobs = {'sha256:base': BASE,
                      'sha256:top': _layer(files=[('app/run', 'x')])}
        self.committer.driver.content_stub.Read.side_effect = (
            lambda request, metadata=None: [
                mock.Mock(data=piece) for piece in self.blobs[request.digest]])
        p = mock.patch.object(commit_cli, '_committer',
                              return_value=self.committer)
        p.start()
        self.addCleanup(p.stop)

    def test_says_every_group_of_the_image(self):
        answer = commit_cli.do_groups({'image': 'sha256:image'})
        self.assertEqual({'groups': {'root': 0, 'audio': 29, 'video': 44}},
                         answer)
        read = [call[0][0].digest for call in
                self.committer.driver.content_stub.Read.call_args_list]
        self.assertEqual(['sha256:top', 'sha256:base'], read)

    def test_says_which_image_has_layers_to_be_fetched(self):
        self.has.return_value = False
        self.assertEqual({'missing': 'sha256:manifest'},
                         commit_cli.do_groups({'image': 'sha256:image'}))

    def test_says_why_it_could_not_be_read(self):
        self.blobs['sha256:top'] = _layer(links=[('etc/group', '/x')])
        answer = commit_cli.do_groups({'image': 'sha256:image'})
        self.assertIn('not a file of its own', answer['unreadable'])


class TestTheContainerIsMadeWithThem(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver._groups_of_images = {}
        p = mock.patch.object(self.driver, 'local_image_id',
                              return_value='sha256:image')
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(self.driver, '_run_commit_cli')
        self.cli = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(self.driver, '_fetch_layers')
        self.fetch = p.start()
        self.addCleanup(p.stop)
        self.container = mock.Mock()

    def _gids(self, names):
        return self.driver._gids_in_image(self.container, 'alpine', names)

    def test_the_image_is_asked_once(self):
        self.cli.return_value = {'groups': {'audio': 29, 'video': 44}}

        self.assertEqual([29, 44], self._gids(['audio', 'video']))
        self.assertEqual([44], self._gids(['video']))

        self.cli.assert_called_once_with(
            {'action': 'groups', 'image': 'sha256:image'})

    def test_layers_the_node_has_not_are_fetched_first(self):
        self.cli.side_effect = [{'missing': 'sha256:manifest'},
                                {'groups': {'audio': 29}}]

        self.assertEqual([29], self._gids(['audio']))

        self.fetch.assert_called_once_with(self.container, 'sha256:image',
                                           'sha256:manifest')

    def test_ones_that_cannot_be_had_are_a_refusal(self):
        self.cli.return_value = {'missing': 'sha256:manifest'}
        self.assertRaises(imagegroups.CannotBeRead, self._gids, ['audio'])

    def test_a_file_that_cannot_be_read_is_a_refusal_of_the_request(self):
        self.cli.return_value = {'unreadable': '/etc/group is too large'}
        error = self.assertRaises(exception.Invalid, self._gids, ['audio'])
        self.assertIn('too large', str(error))

    def test_a_name_it_has_not_fails_as_a_user_it_has_not(self):
        self.cli.return_value = {'groups': {'audio': 29}}
        error = self.assertRaises(imagegroups.NotInTheImage, self._gids,
                                  ['nosuch'])
        self.assertTrue(cri_driver._names_what_its_image_has_not(error))


class TestWhatIsAsked(base.TestCase):

    def test_numbers_go_as_they_are_and_names_are_kept_apart(self):
        container = mock.Mock(group_add=['29', 'audio', 44])
        self.assertEqual([29, 44], cri_driver._supplemental_groups(container))
        self.assertEqual(['audio'], cri_driver._named_groups(container))

    def test_the_context_has_the_numbers_alone(self):
        container = mock.Mock(group_add=['audio', '7'], user=None,
                              privileged=False, healthcheck=None)
        context = cri_driver._linux_security_context(container)
        self.assertIsInstance(context, api_pb2.LinuxContainerSecurityContext)
        self.assertEqual([7], list(context.supplemental_groups))
