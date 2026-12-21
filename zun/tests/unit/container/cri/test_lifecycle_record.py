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

"""What a capsule's container records of its image pull and its creation.

kubelet tells a pod's owner when it pulls an image, how long that took, how
large the image is, and when it created the container. Whoever reports a
capsule as a pod reads the same from here.
"""

import contextlib
from unittest import mock

import grpc

from zun.common import exception
from zun.compute import reasons
from zun.container.cri import driver as cri_driver
from zun.criapi import api_pb2
from zun.image import cache as image_cache
from zun.tests import base


class _RpcError(grpc.RpcError):

    def __init__(self, code, details):
        super().__init__('status = %s details = "%s"' % (code, details))
        self._code = code

    def code(self):
        return self._code


class LifecycleRecordTest(base.TestCase):

    def setUp(self):
        super().setUp()
        p = mock.patch.object(cri_driver.image_guard, 'pulling')
        p.start().return_value.__exit__.return_value = None
        self.addCleanup(p.stop)
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.driver.runtime_stub.Status.return_value = (
            api_pb2.StatusResponse())
        self.driver.runtime_stub.CreateContainer.return_value = (
            api_pb2.CreateContainerResponse(container_id='new'))
        self.driver.image_stub = mock.Mock()
        self.driver.image_stub.PullImage.side_effect = self._pulled
        self.driver.image_stub.ImageStatus.return_value = (
            api_pb2.ImageStatusResponse(image=api_pb2.Image(size=4096)))
        for name, value in (
                ('_get_sandbox_config', api_pb2.PodSandboxConfig()),
                ('_get_container_config', api_pb2.ContainerConfig())):
            p = mock.patch.object(self.driver, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        self.now = 1000.0
        p = mock.patch.object(cri_driver.time, 'time', lambda: self.now)
        p.start()
        self.addCleanup(p.stop)

        self.capsule = mock.Mock(uuid='capsule-1', container_id='sandbox',
                                 runtime='kata', registry_id=None)
        self.member = mock.Mock(
            uuid='member-1', image='nginx:1', container_id='old',
            runtime='kata', registry_id=None,
            healthcheck={'k8s_probe_state': {'restarts': 3}})
        # The row, which is another object than the one being worked on.
        self.row = mock.Mock(
            healthcheck={'k8s_probe_state': {'restarts': 2}})
        p = mock.patch.object(
            cri_driver.objects.Container, 'get_container_any_type',
            return_value=self.row)
        self.read = p.start()
        self.addCleanup(p.stop)
        self.row_during_pull = None

    def _pulled(self, request):
        self.row_during_pull = dict(
            self.row.healthcheck.get('k8s_lifecycle') or {})
        self.now += 2.5
        return api_pb2.PullImageResponse(image_ref='sha256:1')

    def _create(self):
        self.driver._create_container(self.context, self.capsule,
                                      self.member, {})

    def _record(self):
        return self.member.healthcheck['k8s_lifecycle']

    def test_a_pull_and_a_creation_are_recorded(self):
        self._create()
        self.assertEqual({'pull_queued_at': 1000.0,
                          'pulling_at': 1000.0, 'pulled_at': 1002.5,
                          'image_size': 4096, 'created_at': 1002.5},
                         self._record())

    def test_a_pull_can_be_seen_while_it_lasts(self):
        self._create()
        self.assertEqual({'pull_queued_at': 1000.0,
                          'pulling_at': 1000.0}, self.row_during_pull)
        self.row.save.assert_called()

    def test_a_failed_pull_is_kept_in_words_for_the_tenant(self):
        self.driver.image_stub.PullImage.side_effect = _RpcError(
            grpc.StatusCode.UNKNOWN,
            'failed to pull and unpack image: lookup registry on '
            '10.0.0.53:53: no such host')
        self.assertRaises(Exception, self._create)      # noqa: H202
        record = self.row.healthcheck['k8s_lifecycle']
        self.assertEqual(1, record['pull_failed_total'])
        self.assertEqual(reasons.REGISTRY_UNREACHABLE, record['pull_error'])
        self.assertEqual(1000.0, record['pull_failed_at'])
        self.assertNotIn('pulled_at', record)
        self.driver.runtime_stub.CreateContainer.assert_not_called()

    def test_a_failed_pull_does_not_count_as_a_restart(self):
        """The tally a restart raised first is only kept if it happened.

        Kept on every failed pull, an on-failure container would use up its
        retries on a registry that is down.
        """
        self.driver.image_stub.PullImage.side_effect = _RpcError(
            grpc.StatusCode.UNKNOWN, 'failed to pull image: not found')
        self.assertRaises(Exception, self._create)      # noqa: H202
        self.assertEqual({'restarts': 2},
                         self.row.healthcheck['k8s_probe_state'])
        self.member.save.assert_not_called()

    def _with_cache(self, present, policy, error=None):
        self.member.image_pull_policy = policy
        self.member.registry = None
        images = mock.Mock()

        @contextlib.contextmanager
        def locate(container, registry):
            self.now += 1
            if error:
                raise error
            yield image_cache.Found('h/p/nginx@sha256:1', 'h', 'me', 'pw',
                                    present)
        images.locate = locate
        p = mock.patch.object(image_cache, 'get', return_value=images)
        p.start()
        self.addCleanup(p.stop)

    def test_an_image_the_tenant_has_is_not_pulled(self):
        # kubelet says "already present on machine", and no Pulling.
        self._with_cache(True, 'ifnotpresent')
        self.member.healthcheck = {'k8s_lifecycle': {'pulled_at': 2.0}}
        self._create()
        self.assertEqual({'pull_queued_at': 1000.0}, self.row_during_pull)
        self.assertEqual({'pull_queued_at': 1000.0, 'present_at': 1003.5,
                          'image_size': 4096,
                          'created_at': 1003.5}, self._record())

    def test_an_image_the_tenant_does_not_have(self):
        for policy in ('always', 'ifnotpresent', None):
            self.now = 1000.0
            self._with_cache(False, policy)
            self._create()
            self.assertEqual({'pull_queued_at': 1000.0,
                              'pulling_at': 1000.0}, self.row_during_pull)
            self.assertEqual({'pull_queued_at': 1000.0,
                              'pulling_at': 1000.0, 'pulled_at': 1003.5,
                              'image_size': 4096, 'created_at': 1003.5},
                             self._record())

    def test_not_found_was_looked_for_unless_never(self):
        for policy, looked in (('always', True), ('ifnotpresent', True),
                               ('never', False)):
            self.now = 1000.0
            self._with_cache(False, policy,
                             exception.ImageNotFound(image='nginx:1'))
            self.assertRaises(exception.ImageNotFound, self._create)
            record = self.row.healthcheck['k8s_lifecycle']
            self.assertEqual(looked, 'pulling_at' in record, policy)
            self.assertEqual(1001.0, record['pull_failed_at'])

    def test_the_next_run_starts_over_but_keeps_the_failures(self):
        failures = {'pull_failed_total': 2, 'pull_failed_at': 900.0,
                    'pull_error': 'x'}
        self.member.healthcheck = {'k8s_lifecycle': dict(
            failures, pulling_at=1.0, pulled_at=2.0, image_size=1,
            created_at=3.0)}
        self._create()
        self.assertEqual(dict(failures, pull_queued_at=1000.0,
                              pulling_at=1000.0),
                         self.row_during_pull)
        self.assertEqual(
            dict(failures, pull_queued_at=1000.0,
                 pulling_at=1000.0, pulled_at=1002.5,
                 image_size=4096, created_at=1002.5), self._record())

    def test_a_pull_that_ran_out_of_time_is_an_image_not_pulled(self):
        """What the runtime says then does not mention a pull.

        kubezun tries a capsule again by this sentence. Told only that the
        container could not be created, it failed the pod.
        """
        for code, details in (
                (grpc.StatusCode.DEADLINE_EXCEEDED, 'Deadline Exceeded'),
                (grpc.StatusCode.UNAVAILABLE, 'Socket closed')):
            self.driver.image_stub.PullImage.side_effect = _RpcError(
                code, details)
            e = self.assertRaises(Exception, self._create)  # noqa: H202
            self.assertEqual(
                reasons.IMAGE_NOT_PULLED,
                reasons.for_tenant(e, reasons.NOT_CREATED))

    def test_recording_never_fails_the_container(self):
        self.read.side_effect = exception.ContainerNotFound(container='x')
        self.driver.image_stub.ImageStatus.side_effect = _RpcError(
            grpc.StatusCode.UNAVAILABLE, 'gone')
        self._create()
        self.assertEqual('new', self.member.container_id)
        self.assertEqual({'pull_queued_at': 1000.0,
                          'pulling_at': 1000.0, 'pulled_at': 1002.5,
                          'created_at': 1002.5}, self._record())

    def test_a_container_of_its_own_can_be_left_out_of_the_cache(self):
        self._with_cache(True, 'ifnotpresent')
        self.capsule.healthcheck = {}
        self.capsule.image = 'nginx:1'
        self.capsule.registry_id = None
        self.capsule.capsule_id = None
        self.member.capsule_id = 1
        for containers, pulled in ((True, 'h/p/nginx@sha256:1'),
                                   (False, 'nginx:1')):
            self.config(containers=containers, group='image_cache')
            self.driver.image_stub.PullImage.reset_mock()
            self.driver._create_container(self.context, self.capsule,
                                          self.capsule, {}, start=False)
            request = self.driver.image_stub.PullImage.call_args[0][0]
            self.assertEqual(pulled, request.image.image)
        # A capsule's own still goes through it.
        self._create()
        request = self.driver.image_stub.PullImage.call_args[0][0]
        self.assertEqual('h/p/nginx@sha256:1', request.image.image)

    def test_a_container_of_its_own_records_nothing(self):
        # Its healthcheck is what its owner asked for, and shown as such.
        self.capsule.healthcheck = {}
        self.capsule.image = 'nginx:1'
        self.driver._create_container(self.context, self.capsule,
                                      self.capsule, {}, start=False)
        self.assertEqual({}, self.capsule.healthcheck)
        self.read.assert_not_called()


class PullCredentialTest(base.TestCase):
    """Whose credential an image is pulled with, and who gets to see it."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(cri_driver.image_guard, 'pulling')
        p.start().return_value.__exit__.return_value = None
        self.addCleanup(p.stop)
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.image_stub = mock.Mock()
        self.registry = mock.Mock(domain='harbor.example.com',
                                  username='me', password='secret')
        p = mock.patch.object(cri_driver.objects.Registry, 'get_by_id',
                              return_value=self.registry)
        self.read = p.start()
        self.addCleanup(p.stop)

    def _auth(self, image, registry_id=7):
        self.driver._pull_image(self.context, mock.Mock(
            uuid='u', image=image, registry_id=registry_id))
        request = self.driver.image_stub.PullImage.call_args[0][0]
        return request.auth if request.HasField('auth') else None

    def test_the_credential_goes_with_the_pull(self):
        auth = self._auth('harbor.example.com/team/app:1')
        self.assertEqual(
            ('me', 'secret', 'https://harbor.example.com'),
            (auth.username, auth.password, auth.server_address))

    def test_not_to_another_registry(self):
        for image in ('ghcr.io/team/app:1', 'team/app', 'app',
                      'harbor.example.com:8443/team/app'):
            self.assertIsNone(self._auth(image), image)

    def test_docker_hub_by_any_of_its_names(self):
        for domain in ('docker.io', 'https://index.docker.io/v1/',
                       'registry-1.docker.io'):
            self.registry.domain = domain
            for image in ('team/app', 'docker.io/team/app'):
                # The host containerd speaks to, which is what it compares.
                self.assertEqual('https://registry-1.docker.io',
                                 self._auth(image).server_address)

    def test_a_changed_password_counts_from_the_next_pull(self):
        self._auth('harbor.example.com/app')
        self.registry.password = 'new'
        self.assertEqual('new',
                         self._auth('harbor.example.com/app').password)

    def test_none_without_a_registry(self):
        self.assertIsNone(self._auth('harbor.example.com/app', None))
        self.read.assert_not_called()

    def test_a_refused_credential_is_told_as_access_denied(self):
        self.driver.image_stub.PullImage.side_effect = _RpcError(
            grpc.StatusCode.UNKNOWN,
            'failed to pull and unpack image: failed to resolve reference: '
            'failed to authorize: 401 Unauthorized')
        e = self.assertRaises(Exception, self._auth,        # noqa: H202
                              'harbor.example.com/app')
        self.assertEqual(reasons.IMAGE_DENIED,
                         reasons.for_tenant(e, reasons.NOT_CREATED))
        self.assertNotIn('secret', str(e))
