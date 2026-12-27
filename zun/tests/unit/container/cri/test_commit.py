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

"""Making an image out of a container, on containerd.

The layer itself is containerd's to compute -- a deletion inside a
container is a whiteout in the layer, and that is the part worth
delegating. What is assembled here is the config and the manifest that
name it, and the labels that keep the pieces from being collected.
"""

import datetime
import json
from unittest import mock

from zun.container.cri import commit as cri_commit
from zun.criapi import api_pb2
from zun.criapi import ctrd_images_pb2
from zun.tests import base


def _descriptor(digest='sha256:layer', size=10, uncompressed='sha256:diff'):
    return ctrd_images_pb2.Descriptor(
        media_type=cri_commit.LAYER_MEDIA_TYPE, digest=digest, size=size,
        annotations={cri_commit.UNCOMPRESSED: uncompressed}
        if uncompressed else {})


_MANIFEST = {
    'schemaVersion': 2,
    'mediaType': 'application/vnd.oci.image.manifest.v1+json',
    'config': {'mediaType': 'application/vnd.oci.image.config.v1+json',
               'digest': 'sha256:cfg', 'size': 3},
    'layers': [{'mediaType': cri_commit.LAYER_MEDIA_TYPE,
                'digest': 'sha256:base', 'size': 5}],
}
_CONFIG = {'rootfs': {'type': 'layers', 'diff_ids': ['sha256:basediff']}}


class CommitTest(base.TestCase):

    def setUp(self):
        super(CommitTest, self).setUp()
        self.driver = mock.Mock()
        self.driver.ctrd_image_stub.Get.return_value.image.target = \
            ctrd_images_pb2.Descriptor(
                media_type='application/vnd.oci.image.manifest.v1+json',
                digest='sha256:manifest', size=7)
        self.committer = cri_commit.Committer(self.driver, 'overlayfs', ())
        self.container = mock.Mock(uuid='u-1', container_id='c-1',
                                   image='harbor/proj/app:v1')
        self.written = []

        def blobs(digest):
            if digest == 'sha256:manifest':
                return json.dumps(_MANIFEST).encode()
            if digest == 'sha256:cfg':
                return json.dumps(_CONFIG).encode()
            raise AssertionError('unexpected blob %s' % digest)

        self.committer.read_blob = blobs

        def write(data, labels=None):
            self.written.append((data, labels or {}))
            return {'digest': 'sha256:w%d' % len(self.written),
                    'size': len(data)}

        self.committer.write_blob = write

    def _commit(self, layer=None):
        with mock.patch.object(self.committer, 'diff_layer',
                               return_value=layer or _descriptor()):
            return self.committer.commit(self.container, 'repo:tag',
                                         source='proj/app')

    def test_the_new_layer_is_named_in_the_config_by_its_diff_id(self):
        self._commit()
        config = json.loads(self.written[0][0])

        self.assertEqual(['sha256:basediff', 'sha256:diff'],
                         config['rootfs']['diff_ids'])

    def test_the_image_says_when_it_was_made(self):
        """And so no two commits are one image, as with docker."""
        with mock.patch.object(cri_commit.timeutils, 'utcnow',
                               return_value=datetime.datetime(
                                   2026, 12, 27, 15, 30)):
            self._commit()
        config = json.loads(self.written[0][0])

        self.assertEqual('2026-12-27T15:30:00Z', config['created'])
        self.assertEqual('2026-12-27T15:30:00Z',
                         config['history'][-1]['created'])

    def test_the_new_layer_is_appended_to_the_manifest(self):
        self._commit()
        manifest = json.loads(self.written[1][0])

        self.assertEqual(['sha256:base', 'sha256:layer'],
                         [entry['digest'] for entry in manifest['layers']])

    def test_the_manifest_points_at_the_new_config(self):
        self._commit()
        manifest = json.loads(self.written[1][0])

        self.assertEqual('sha256:w1', manifest['config']['digest'])

    def test_the_manifest_carries_the_labels_that_keep_its_parts(self):
        """Unreferenced blobs are collected out from under the manifest."""
        self._commit()
        labels = self.written[1][1]

        self.assertEqual('sha256:w1',
                         labels['containerd.io/gc.ref.content.config'])
        self.assertEqual('sha256:base',
                         labels['containerd.io/gc.ref.content.l.0'])
        self.assertEqual('sha256:layer',
                         labels['containerd.io/gc.ref.content.l.1'])

    def test_the_image_records_where_its_blobs_came_from(self):
        self._commit()
        image = self.driver.ctrd_image_stub.Create.call_args.args[0].image

        self.assertEqual('proj/app', image.labels[cri_commit.SOURCE_LABEL])

    def test_a_layer_without_the_annotation_still_gets_its_diff_id(self):
        """Read back rather than guessed: see DiffIdTest."""
        with mock.patch.object(self.committer, 'diff_id',
                               return_value='sha256:computed') as read:
            self._commit(_descriptor(uncompressed=None))

        read.assert_called_once()
        config = json.loads(self.written[0][0])
        self.assertEqual(['sha256:basediff', 'sha256:computed'],
                         config['rootfs']['diff_ids'])


class _Refused(cri_commit.grpc.RpcError):
    def __init__(self, code):
        super().__init__()
        self._code = code

    def code(self):
        return self._code


class CommitKeepsHowItWasStartedTest(base.TestCase):
    """docker commits the container's config, not the image's."""

    def _config(self, base_config, **started_with):
        config = {'config': dict(base_config)}
        cri_commit.apply_container(config['config'], started_with)
        return config['config']

    def test_a_command_replaces_the_image_s(self):
        self.assertEqual(
            {'Entrypoint': ['/e'], 'Cmd': ['sleep', '60']},
            self._config({'Entrypoint': ['/e'], 'Cmd': ['sh']},
                         command=['sleep', '60']))

    def test_an_entrypoint_of_its_own_does_not_keep_the_image_s_command(self):
        self.assertEqual(
            {'Entrypoint': ['/mine'], 'Cmd': None},
            self._config({'Entrypoint': ['/e'], 'Cmd': ['sh']},
                         entrypoint=['/mine']))

    def test_the_rest_is_laid_over_the_image_s(self):
        self.assertEqual(
            {'Env': ['PATH=/bin', 'A=2'], 'WorkingDir': '/srv',
             'User': 'web', 'Cmd': ['sh']},
            self._config({'Env': ['A=1', 'PATH=/bin'], 'Cmd': ['sh']},
                         environment={'A': '2'}, workdir='/srv',
                         user='web'))

    def test_labels_and_ports_are_added_to_the_image_s(self):
        self.assertEqual(
            {'Labels': {'a': 'image', 'b': 'mine', 'c': 'mine'},
             'ExposedPorts': {'80/tcp': {}, '53/udp': {}}},
            self._config({'Labels': {'a': 'image', 'b': 'image'},
                          'ExposedPorts': {'80/tcp': {}}},
                         labels={'b': 'mine', 'c': 'mine'},
                         exposed_ports=['53/udp']))

    def test_nothing_asked_for_changes_nothing(self):
        self.assertEqual({'Cmd': ['sh']}, self._config({'Cmd': ['sh']}))


class CommitOverANameInUseTest(CommitTest):
    """docker's commit moves a tag that names another image already."""

    def test_the_name_is_moved(self):
        images = self.driver.ctrd_image_stub
        images.Create.side_effect = _Refused(
            cri_commit.grpc.StatusCode.ALREADY_EXISTS)

        self.assertEqual('sha256:w2', self._commit())

        image = images.Update.call_args.args[0].image
        self.assertEqual('repo:tag', image.name)
        self.assertEqual('sha256:w2', image.target.digest)

    def test_any_other_refusal_stops_the_commit(self):
        images = self.driver.ctrd_image_stub
        images.Create.side_effect = _Refused(
            cri_commit.grpc.StatusCode.UNAVAILABLE)

        self.assertRaises(cri_commit.grpc.RpcError, self._commit)
        images.Update.assert_not_called()


class CommitOnAnImageInPartTest(CommitTest):
    """containerd does not fetch a layer whose snapshot it has already.

    The image runs, and cannot be pushed as the base of another.
    """

    def test_a_layer_that_is_not_here_is_said_before_anything_is_written(
            self):
        self.driver.content_stub.Info.side_effect = _Refused(
            cri_commit.grpc.StatusCode.NOT_FOUND)

        error = self.assertRaises(cri_commit.LayersNotHere, self._commit)

        self.assertEqual('sha256:manifest', error.manifest)
        self.assertEqual([], self.written)

    def test_not_being_able_to_ask_is_not_an_absent_layer(self):
        self.driver.content_stub.Info.side_effect = _Refused(
            cri_commit.grpc.StatusCode.UNAVAILABLE)

        self.assertRaises(cri_commit.grpc.RpcError, self._commit)


class DiffLayerTest(base.TestCase):

    def setUp(self):
        super(DiffLayerTest, self).setUp()
        self.driver = mock.Mock()
        self.driver.snapshot_stub.Stat.return_value.info.parent = 'parent-1'
        mount = mock.Mock(type='overlay', source='overlay', target='',
                          options=['upperdir=/up'])
        self.driver.snapshot_stub.View.return_value.mounts = [mount]
        self.driver.snapshot_stub.Mounts.return_value.mounts = [mount]
        self.committer = cri_commit.Committer(self.driver, 'overlayfs', ())

    def test_the_diff_is_taken_against_the_image_the_container_started_from(
            self):
        self.committer.diff_layer('c-1')
        view = self.driver.snapshot_stub.View.call_args.args[0]

        self.assertEqual('parent-1', view.parent)

    def test_the_temporary_view_is_removed(self):
        self.committer.diff_layer('c-1')

        self.driver.snapshot_stub.Remove.assert_called_once()

    def test_it_is_removed_even_when_the_diff_fails(self):
        self.driver.diff_stub.Diff.side_effect = RuntimeError('no')

        self.assertRaises(RuntimeError, self.committer.diff_layer, 'c-1')
        self.driver.snapshot_stub.Remove.assert_called_once()


class StubsDoNotShadowEachOtherTest(base.TestCase):
    """Two image services, and only one of them pulls.

    The CRI's image service pulls, lists and removes; containerd's own
    image store is where a commit records what it made. Giving them the
    same attribute cost every container on the node -- pulling went
    looking for a call the other stub has not got -- and no test saw it,
    because a test that mocks the driver mocks the collision away too.
    """

    def _driver(self):
        from zun.container.cri import driver as cri_driver
        with mock.patch.object(cri_driver.grpc, 'insecure_channel'):
            with mock.patch.object(cri_driver.img_driver,
                                   'load_image_driver'):
                with mock.patch.object(cri_driver.CONF, 'image_driver_list',
                                       []):
                    driver = cri_driver.CriDriver()
                    # The stubs are made on first use; make them while
                    # the channel is still the mock.
                    driver._connect()
                    return driver

    def test_the_cri_image_service_still_pulls(self):
        self.assertTrue(hasattr(self._driver().image_stub, 'PullImage'))

    def test_containerd_s_image_store_is_reachable_separately(self):
        driver = self._driver()

        self.assertTrue(hasattr(driver.ctrd_image_stub, 'Create'))
        self.assertFalse(hasattr(driver.ctrd_image_stub, 'PullImage'))


class DiffIdTest(base.TestCase):
    """The config names a layer by its uncompressed digest.

    containerd annotates it when it has one. When it does not, the
    digest is read back out of the layer rather than guessed -- a
    config naming the wrong one produces an image that pulls and then
    will not unpack.
    """

    def setUp(self):
        super(DiffIdTest, self).setUp()
        self.driver = mock.Mock()
        self.committer = cri_commit.Committer(self.driver, 'overlayfs', ())

    def test_the_annotation_is_used_when_it_is_there(self):
        self.driver.content_stub.Read.return_value = []

        self.assertEqual('sha256:diff',
                         self.committer.diff_id(_descriptor()))
        self.driver.content_stub.Read.assert_not_called()

    def test_otherwise_it_is_computed_from_the_layer(self):
        import gzip
        import hashlib
        raw = b'a tar would be here'
        packed = gzip.compress(raw)
        self.driver.content_stub.Read.return_value = [
            mock.Mock(data=packed[:5]), mock.Mock(data=packed[5:])]

        self.assertEqual('sha256:' + hashlib.sha256(raw).hexdigest(),
                         self.committer.diff_id(_descriptor(
                             uncompressed=None)))


class CommitRunsInItsOwnProcessTest(base.TestCase):
    """A streaming read never returns under eventlet's monkey patching.

    The gRPC core signals completion on a native thread and the waiter
    it must wake is a green one only the hub can run. Measured on this
    stack: unary calls are fine, a streaming read hangs so hard that
    eventlet.Timeout cannot interrupt it, and the compute service
    stopped answering its heartbeat until restarted. So the work
    happens where nothing is patched.
    """

    def _driver(self):
        from zun.container.cri import driver as cri_driver
        driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        # What the runtime would answer; see _snapshotter_of().
        driver._snapshotters = {}
        driver.runtime_stub = mock.Mock()
        driver.runtime_stub.ContainerStatus.return_value = mock.Mock(
            info={'info': '{"snapshotter": "overlayfs"}'})
        return cri_driver, driver

    def test_commit_goes_out_to_the_helper(self):
        cri_driver, driver = self._driver()
        container = mock.Mock(uuid='u-1', container_id='c-1',
                              image='harbor/proj/app:v1', entrypoint=None,
                              command=None, environment=None, workdir=None,
                              user=None, labels=None, exposed_ports=None)
        with mock.patch.object(cri_driver.utils, 'execute',
                               return_value=('{"digest": "sha256:x"}', '')
                               ) as ran:
            made = driver.commit({}, container, 'repo', 'tag')

        # As docker answers it: the image's id, and not its name.
        self.assertEqual({'Id': 'sha256:x'}, made)
        self.assertIn(driver._CLI, ran.call_args.args)

    def test_what_the_container_was_started_with_goes_along(self):
        cri_driver, driver = self._driver()
        container = mock.Mock(
            uuid='u-1', container_id='c-1', image='harbor/proj/app:v1',
            entrypoint=None, command=['sleep', 60], workdir='/srv',
            user=None, environment={'A': '1', 'B': None},
            labels={'l': 'v'}, exposed_ports={'80/tcp': {}})
        with mock.patch.object(cri_driver.utils, 'execute',
                               return_value=('{"digest": "sha256:x"}', '')
                               ) as ran:
            driver.commit({}, container, 'repo', 'tag')

        self.assertEqual(
            {'command': ['sleep', '60'], 'workdir': '/srv',
             'environment': {'A': '1'}, 'labels': {'l': 'v'},
             'exposed_ports': ['80/tcp']},
            json.loads(ran.call_args.kwargs['process_input'])['started_with'])

    def test_the_secret_travels_on_stdin_not_the_command_line(self):
        """A registry password on a command line is a password in ps."""
        cri_driver, driver = self._driver()
        registry = mock.Mock(username='robot', password='s3cret')
        with mock.patch.object(cri_driver.utils, 'execute',
                               return_value=('{"name": "n"}', '')) as ran:
            driver.push_image({}, 'harbor.tue.jp/proj/app', 'v1', registry,
                              None)

        self.assertNotIn('s3cret', ' '.join(str(a)
                                            for a in ran.call_args.args))
        self.assertIn('s3cret', ran.call_args.kwargs['process_input'])

    def _commit_with(self, answers, repo_digests, project=None):
        """Commit with these answers of the helper. Returns its requests."""
        cri_driver, driver = self._driver()
        driver.image_stub = mock.Mock()
        driver.image_stub.ImageStatus.return_value = (
            api_pb2.ImageStatusResponse(image=api_pb2.Image(
                id='sha256:i', repo_digests=repo_digests)))
        container = mock.Mock(uuid='u-1', container_id='c-1',
                              project_id='p1', image='alpine:3',
                              registry=None, entrypoint=None, command=None,
                              environment=None, workdir=None, user=None,
                              labels=None, exposed_ports=None)
        images = project and mock.Mock(
            credential=mock.Mock(return_value=project))
        requests = []

        def execute(*args, **kwargs):
            requests.append(json.loads(kwargs['process_input']))
            return json.dumps(answers[len(requests) - 1]), ''

        with mock.patch.object(cri_driver.utils, 'execute', execute), \
                mock.patch.object(cri_driver.image_cache, 'for_container',
                                  return_value=images):
            try:
                driver.commit({}, container, 'repo', 'tag')
            except Exception as e:
                return requests, e
        return requests, None

    def test_layers_that_are_not_here_are_fetched_and_it_is_tried_again(self):
        project = mock.Mock(host='h', username='robot', password='s3cret')
        requests, error = self._commit_with(
            [{'missing': 'sha256:m'}, {'name': 'n'}, {'digest': 'sha256:x'}],
            ['h/cache-p2/alpine@sha256:index', 'h/cache-p1/alpine@sha256:i'],
            project)

        self.assertIsNone(error)
        self.assertEqual(['commit', 'fetch', 'commit'],
                         [r['action'] for r in requests])
        # The tenant's own project, and the manifest of this platform.
        self.assertEqual('h/cache-p1/alpine@sha256:m', requests[1]['name'])
        self.assertEqual(('robot', 's3cret'), (requests[1]['username'],
                                               requests[1]['password']))

    def test_the_credential_goes_to_its_own_registry_only(self):
        project = mock.Mock(host='h', username='robot', password='s3cret')
        requests, _error = self._commit_with(
            [{'missing': 'sha256:m'}, {'name': 'n'}, {'digest': 'sha256:x'}],
            ['other.example/alpine@sha256:i'], project)

        self.assertIsNone(requests[1]['username'])
        self.assertIsNone(requests[1]['password'])

    def test_layers_nobody_has_any_more_fail_the_commit(self):
        requests, error = self._commit_with(
            [{'missing': 'sha256:m'}, {'error': 'not found'}],
            ['h/cache-p1/alpine@sha256:i'],
            mock.Mock(host='h', username='robot', password='s3cret'))

        self.assertIn('layers of the image', str(error))
        self.assertEqual(2, len(requests))

    def test_it_is_not_fetched_over_and_over(self):
        requests, error = self._commit_with(
            [{'missing': 'sha256:m'}, {'name': 'n'},
             {'missing': 'sha256:m'}], ['h/cache-p1/alpine@sha256:i'],
            mock.Mock(host='h', username='robot', password='s3cret'))

        self.assertIn('layers of the image', str(error))
        self.assertEqual(3, len(requests))

    def test_a_refused_push_is_raised_not_logged_away(self):
        cri_driver, driver = self._driver()
        with mock.patch.object(cri_driver.utils, 'execute',
                               return_value=('{"error": "no such repo"}',
                                             '')):
            error = self.assertRaises(
                Exception, driver.push_image, {},
                'harbor.tue.jp/proj/app', 'v1', None, None)

        self.assertIn('no such repo', str(error))

    def test_a_name_without_a_registry_is_refused_before_anything_runs(self):
        cri_driver, driver = self._driver()
        with mock.patch.object(cri_driver.utils, 'execute') as ran:
            self.assertRaises(Exception, driver.push_image, {}, 'app', 'v1',
                              None, None)

        ran.assert_not_called()


class WritingContentThatIsAlreadyThereTest(base.TestCase):
    """Content is addressed by what it is.

    A blob already in the store is the blob being written -- committing
    the same container twice writes the same config -- so that is a
    success with nothing left to do, not a collision.
    """

    def setUp(self):
        super(WritingContentThatIsAlreadyThereTest, self).setUp()
        self.driver = mock.Mock()
        self.committer = cri_commit.Committer(self.driver, 'overlayfs', ())

    class _Refused(cri_commit.grpc.RpcError):
        def __init__(self, code):
            super().__init__()
            self._code = code

        def code(self):
            return self._code

    def _error(self, code):
        return self._Refused(code)

    def test_already_exists_is_not_a_failure(self):
        self.driver.content_stub.Write.side_effect = self._error(
            cri_commit.grpc.StatusCode.ALREADY_EXISTS)

        written = self.committer.write_blob(b'hello')

        self.assertEqual(cri_commit.digest_of(b'hello'), written['digest'])

    def test_any_other_refusal_still_stops_the_commit(self):
        self.driver.content_stub.Write.side_effect = self._error(
            cri_commit.grpc.StatusCode.PERMISSION_DENIED)

        self.assertRaises(cri_commit.grpc.RpcError,
                          self.committer.write_blob, b'hello')
