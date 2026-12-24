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

import datetime
from unittest import mock

import fixtures
from keystoneauth1 import exceptions as ka_exception
from oslo_utils import timeutils

from zun.common import exception
import zun.conf
from zun.container.cri import driver as cri_driver
from zun.db import api as dbapi
from zun.db.sqlalchemy import api as db_api
from zun.image import cache
from zun.image import harbor
from zun.tests import base
from zun.tests.unit.db import base as db_base

D1, D2 = ('sha256:' + c * 64 for c in '12')
PROJECT = cache.Project('harbor.example.com', 'cache-p', 'push-p',
                        'robot$zun', 'pw')
REPO = 'cache-p/ghcr.io/org/app'


class ImageDigestTest(db_base.DbTestCase):

    def test_one_per_project_architecture_and_name(self):
        def get(*key):
            return dbapi.get_image_digest(self.context, *key)[0]

        key = ('p', 'amd64', 'ghcr.io/org/app:v1')
        self.assertIsNone(get(*key))
        dbapi.set_image_digest(self.context, *key, D1)
        for other in (('q',) + key[1:], ('p', 'arm64', key[2]),
                      key[:2] + ('ghcr.io/org/app:V1',)):
            self.assertIsNone(get(*other), other)
        dbapi.set_image_digest(self.context, *key, D2)
        dbapi.set_image_digest(self.context, *key, D2)
        self.assertEqual(D2, get(*key))

    def test_when_it_was_last_pulled(self):
        key = ('p', 'amd64', 'ghcr.io/org/app:v1')
        self.assertEqual((None, None),
                         dbapi.get_image_digest(self.context, *key))
        times = [datetime.datetime(2026, 1, 1, 0, n) for n in range(3)]
        # The same digest again counts too.
        for now in times:
            with mock.patch('oslo_utils.timeutils.utcnow', return_value=now):
                dbapi.set_image_digest(self.context, *key, D1)
            self.assertEqual((D1, now),
                             dbapi.get_image_digest(self.context, *key))

    def test_two_nodes_at_once(self):
        key = ('p', 'amd64', 'ghcr.io/org/app:v1')
        dbapi.set_image_digest(self.context, *key, D1)
        update = db_api.Connection._update_image_digest
        calls = []

        def not_there_yet(*args):
            calls.append(args)
            return len(calls) > 1 and update(*args)

        with mock.patch.object(db_api.Connection, '_update_image_digest',
                               not_there_yet):
            dbapi.set_image_digest(self.context, *key, D2)
        self.assertEqual(2, len(calls))
        self.assertEqual(D2, dbapi.get_image_digest(self.context, *key)[0])


class LocateTest(db_base.DbTestCase):

    def setUp(self):
        super().setUp()
        self.controller = mock.Mock(spec=cache.Controller)
        self.controller.project.return_value = PROJECT
        self.client = mock.Mock(spec=harbor.HarborClient)
        self.client.platform_digest.return_value = D1
        with mock.patch('platform.machine', return_value='x86_64'):
            self.images = cache.ImageCache(self.controller)
        self.images._client = mock.Mock(return_value=self.client)

    def _pull(self, policy='always', image='ghcr.io/org/app:v1',
              registry=None, project_id='p'):
        with self.images.locate(
                mock.Mock(image=image, project_id=project_id,
                          image_pull_policy=policy), registry) as found:
            return found.ref

    def _asked(self):
        asked = [c[0][1] for c in self.client.platform_digest.call_args_list]
        self.client.platform_digest.reset_mock()
        return asked

    def test_always(self):
        for digest in (D1, D2):
            self.client.platform_digest.return_value = digest
            self.assertEqual('harbor.example.com/%s@%s' % (REPO, digest),
                             self._pull())
            self.client.platform_digest.assert_called_with(
                REPO, 'v1', 'amd64', None)
        self.assertEqual(['v1', 'v1'], self._asked())
        # What Never then runs is what Always pulled last.
        self.assertIn(D2, self._pull('never'))

    def test_whether_the_tenant_had_it(self):
        def present(policy):
            with self.images.locate(
                    mock.Mock(image='ghcr.io/org/app:v1', project_id='p',
                              image_pull_policy=policy)) as found:
                return found.present
        self.assertEqual(
            [False, True, True, False],
            [present(policy) for policy in (
                'ifnotpresent', 'ifnotpresent', 'never', 'always')])
        # Recorded, but gone: it is pulled again.
        self.client.platform_digest.side_effect = [
            exception.ImageNotFound(image='x'), D2]
        self.assertFalse(present('ifnotpresent'))

    def test_if_not_present(self):
        self._pull('ifnotpresent')
        self.assertEqual(['v1'], self._asked())
        self._pull('ifnotpresent')
        self.assertEqual([D1], self._asked())
        # Another tenant has no record of its own.
        self._pull('ifnotpresent', project_id='q')
        self.assertEqual(['v1'], self._asked())

    def test_if_not_present_when_the_recorded_one_is_gone(self):
        self._pull()
        self._asked()
        self.client.platform_digest.side_effect = [
            exception.ImageNotFound(image='x'), D2]
        self.assertIn(D2, self._pull('ifnotpresent'))
        self.assertEqual([D1, 'v1'], self._asked())
        self.client.platform_digest.side_effect = None
        self.assertIn(D2, self._pull('never'))

    def test_never(self):
        self.assertRaises(exception.ImageNotFound, self._pull, 'never')
        self._pull()
        self._asked()
        self.client.is_cached.return_value = False
        # Harbor stores what it passed on minutes later.
        self.assertIn(D1, self._pull('never'))
        later = timeutils.utcnow() + datetime.timedelta(minutes=16)
        with mock.patch('oslo_utils.timeutils.utcnow', return_value=later):
            for _time in range(2):
                self.assertRaises(exception.ImageNotFound,
                                  self._pull, 'never')
        self.client.is_cached.return_value = True
        self.assertIn(D1, self._pull('never'))
        self.client.is_cached.assert_called_with(
            'cache-p', 'ghcr.io/org/app', D1)
        # Asking for a manifest would have Harbor go and get it.
        self.assertEqual([], self._asked())
        self.assertRaises(exception.ImageNotFound, self._pull, 'never',
                          project_id='q')

    def test_never_is_not_a_pull(self):
        self._pull()
        self.client.is_cached.return_value = False
        self.client.keep.reset_mock()
        now = timeutils.utcnow()
        for minutes, ok in ((10, True), (20, False)):
            later = now + datetime.timedelta(minutes=minutes)
            with mock.patch('oslo_utils.timeutils.utcnow',
                            return_value=later):
                if ok:
                    self._pull('never')
                else:
                    self.assertRaises(exception.ImageNotFound,
                                      self._pull, 'never')
        self.client.keep.assert_not_called()

    def test_harbor_is_made_to_keep_what_the_node_had(self):
        later = []
        self.useFixture(fixtures.MockPatchObject(
            cache.utils, 'spawn_worker',
            side_effect=lambda f, *a, **kw: later.append((f, a, kw))))
        slept = self.useFixture(fixtures.MockPatchObject(
            cache.time, 'sleep')).mock
        self.client.is_cached.return_value = False
        for policy in ('always', 'ifnotpresent'):
            self._pull(policy)
            # Not while the container waits: a pull that brought the
            # layers through Harbor has it store them by itself.
            self.client.keep.assert_not_called()
            f, a, kw = later.pop()
            f(*a, **kw)
            self.assertIn(mock.call(zun.conf.CONF.image_cache.store_after),
                          slept.call_args_list)
            slept.reset_mock()
            self.client.keep.assert_called_once_with(REPO, D1)
            self.client.keep.reset_mock()
        # Stored meanwhile: nothing is read again.
        self._pull()
        self.client.is_cached.return_value = True
        f, a, kw = later.pop()
        f(*a, **kw)
        self.client.keep.assert_not_called()
        self._pull()
        self.assertEqual([], later)
        # One image is read once, however many containers asked meanwhile.
        self.client.is_cached.return_value = False
        self._pull()
        self._pull()
        self.assertEqual(1, len(later))
        f, a, kw = later.pop()
        f(*a, **kw)
        self._pull()
        self.assertEqual(1, len(later))
        # A read that failed is tried again by the next pull.
        self.client.keep.side_effect = exception.ZunException('x')
        f, a, kw = later.pop()
        f(*a, **kw)
        self._pull()
        self.assertEqual(1, len(later))
        # The container has its image: it starts whatever comes of this.
        self.client.is_cached.side_effect = exception.ZunException('x')
        self.assertIn(D1, self._pull())

    def test_what_was_read_is_seen_stored(self):
        """Harbor stores a manifest only if its layers come while it waits.

        It waits about two minutes from the manifest's GET: an image read
        more slowly than that is not stored, and that is said.
        """
        self.useFixture(fixtures.MockPatchObject(cache.time, 'sleep'))
        key = ('cache-p', 'ghcr.io/org/app', D1)
        for answers, said in (([False, False, True], 'info'),
                              ([False] * 50, 'warning')):
            self.client.is_cached.side_effect = answers
            self.client.is_cached.reset_mock()
            self.client.keep.reset_mock()
            with mock.patch.object(cache, 'LOG') as log:
                self.images._keep_later(PROJECT, REPO, D1, key)
            self.client.keep.assert_called_once_with(REPO, D1)
            self.assertTrue(getattr(log, said).called, said)
            if said == 'warning':
                self.assertIn('not stored', log.warning.call_args[0][0])
                self.assertEqual(1 + cache._STORED_CHECKS,
                                 self.client.is_cached.call_count)
        self.client.is_cached.side_effect = None

    def test_a_pull_that_failed_is_not_recorded(self):
        def fail():
            with self.images.locate(mock.Mock(
                    image='ghcr.io/org/app:v1', project_id='p',
                    image_pull_policy='always')):
                raise ValueError()
        self.assertRaises(ValueError, fail)
        self.assertRaises(exception.ImageNotFound, self._pull, 'never')

    def test_names(self):
        for image, repository, reference in (
                ('nginx', 'cache-p/docker.io/library/nginx', 'latest'),
                ('r.example.com:5000/a@' + D2,
                 'cache-p/r.example.com_5000/a', D2),
                ('harbor.example.com/push-p/app:2', 'push-p/app', '2')):
            self._pull(image=image)
            self.client.platform_digest.assert_called_with(
                repository, reference, 'amd64', None)

    def test_not_what_is_another_tenants_or_on_the_node(self):
        self.client.platform_digest.reset_mock()
        for image in ('harbor.example.com/cache-q/ghcr.io/org/app:v1',
                      'harbor.example.com/push-q/app', D1, D1[7:],
                      'localhost/app', 'Bad/Name'):
            for policy in ('always', 'ifnotpresent', 'never'):
                self.assertRaises(exception.ImageNotFound, self._pull,
                                  policy, image)
        self.client.platform_digest.assert_not_called()

    def test_a_name_other_than_the_recorded_one(self):
        # As a docker container's, whose registry is written apart from it.
        with self.images.locate(
                mock.Mock(image='org/app', project_id='p',
                          image_pull_policy=None),
                name='ghcr.io/org/app:v1') as found:
            self.assertEqual('harbor.example.com/%s@%s' % (REPO, D1),
                             found.ref)
        self.assertEqual(['v1'], self._asked())

    def test_projects_of_before(self):
        self.config(former_cache_projects={'hub': 'docker.io'},
                    former_push_prefix=['old-'], group='image_cache')
        for image, repository in (
                ('hub/library/nginx:1', 'cache-p/docker.io/library/nginx'),
                ('hub/me/app', 'cache-p/docker.io/me/app'),
                ('old-p/app:1', 'push-p/app'),
                ('old-p/a/b:1', 'push-p/a/b')):
            self.assertEqual(
                'harbor.example.com/%s@%s' % (repository, D1),
                self._pull(image='harbor.example.com/' + image), image)
        # Another tenant's, and what only looks like one of them.
        for image in ('old-q/app:1', 'old-/app:1', 'old-pp/app', 'hubs/app'):
            self.assertRaises(exception.ImageNotFound, self._pull,
                              image='harbor.example.com/' + image)

    def test_more_than_one_project_of_before(self):
        # A tenant's project has had two names before the one it has now.
        self.config(former_push_prefix=['old-', 'older-'],
                    group='image_cache')
        for image in ('old-p/app:1', 'older-p/app:1'):
            self.assertEqual(
                'harbor.example.com/push-p/app@%s' % D1,
                self._pull(image='harbor.example.com/' + image), image)
        for image in ('older-q/app:1', 'oldest-p/app:1'):
            self.assertRaises(exception.ImageNotFound, self._pull,
                              image='harbor.example.com/' + image)

    def test_a_robot_whose_password_changed(self):
        self.client.platform_digest.side_effect = [harbor.LoginRefused(), D1]
        self.assertIn(D1, self._pull())
        self.controller.project.assert_called_with('p', fresh=True)
        self.client.platform_digest.side_effect = harbor.LoginRefused()
        self.assertRaises(harbor.LoginRefused, self._pull)

    def test_a_credential_is_for_the_repository(self):
        registry = mock.Mock(uuid='u' * 36, username='me', password='x')
        self._pull(registry=registry)
        args = self.controller.put_account.call_args[0]
        self.assertEqual(('p', 'ghcr.io/org/app', 'me', 'x'),
                         args[:1] + args[2:])
        self.assertRegex(args[1], '^u{36}[.][0-9a-f]{16}$')
        self.controller.put_account.side_effect = exception.ZunException('x')
        self.assertIn(D1, self._pull(registry=registry))


class ControllerTest(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        self.controller = cache.Controller('https://c.example.com/')
        self.controller._session = self.session = mock.Mock()
        self.now = 1000.0
        self.slept = []

        def sleep(seconds):
            self.slept.append(seconds)
            self.now += seconds
        for name, side_effect in (('monotonic', lambda: self.now),
                                  ('sleep', sleep)):
            p = mock.patch.object(cache.time, name, side_effect=side_effect)
            p.start()
            self.addCleanup(p.stop)

    def _answers(self, *answers):
        self.session.request.side_effect = [
            mock.Mock(status_code=status, headers=headers,
                      json=mock.Mock(return_value=body))
            for status, headers, body in answers]

    ready = (200, {}, {
        'harbor': 'harbor.example.com', 'cache_project': 'cache-p',
        'push_project': 'push-p',
        'robot': {'username': 'robot$zun', 'password': 'pw',
                  'cache_seconds': 600}})

    def test_project(self):
        self._answers((202, {'Retry-After': '3'}, {}), (503, {}, {}),
                      self.ready, self.ready, self.ready)
        self.assertEqual(PROJECT, self.controller.project('p'))
        self.assertEqual([3, 2], self.slept)
        self.controller.project('p')
        self.assertEqual(3, self.session.request.call_count)
        self.controller.project('p', fresh=True)
        self.assertEqual(4, self.session.request.call_count)
        self.now += 601
        self.controller.project('p')
        self.assertEqual(5, self.session.request.call_count)

    def test_project_not_there(self):
        for status in (404, 409, 401):
            self._answers((status, {}, {}))
            self.assertRaises(exception.ZunException,
                              self.controller.project, 'p')
        self.assertEqual([], self.slept)

    def test_gives_up(self):
        self.session.request.side_effect = None
        self.session.request.return_value = mock.Mock(
            status_code=202, headers={'Retry-After': '9999'})
        self.assertRaises(exception.ZunException, self.controller.project,
                          'p')
        self.assertLessEqual(self.now, 1060)

    def test_a_credential_does_not_hold_a_pull_up_for_long(self):
        # What the relay has already, or Harbor, can still do.
        self.session.request.side_effect = ka_exception.ConnectFailure('x')
        self.assertRaises(exception.ImageServiceUnavailable,
                          self.controller.put_account, 'p', 'id', 'prefix',
                          'me', 'pw')
        self.assertLessEqual(self.now, 1010)

    def test_a_failure_is_not_the_clients(self):
        self._answers((500, {}, {}))
        error = self.assertRaises(exception.ImageServiceUnavailable,
                                  self.controller.delete_accounts, 'p', 'u.')
        self.assertEqual(503, error.code)

    def test_put_account_waits_for_the_relay(self):
        self._answers((200, {}, {'generation': 7}),
                      (200, {}, {'synced': False}),
                      (200, {}, {'synced': True}))
        self.controller.put_account('p', 'id', 'ghcr.io/a', 'me', 'x')
        urls = [c[0][0] for c in self.session.request.call_args_list]
        base_url = 'https://c.example.com/v1/projects/p'
        self.assertEqual([base_url + '/accounts/zun/id'] +
                         [base_url + '/sync?generation=7'] * 2, urls)

    def test_put_account_does_not_wait_for_ever(self):
        self.session.request.side_effect = None
        self.session.request.return_value = mock.Mock(
            status_code=200, headers={},
            json=mock.Mock(return_value={'generation': 7, 'synced': False}))
        self.controller.put_account('p', 'id', 'ghcr.io/a', 'me', 'x')
        self.assertLessEqual(self.now, 1010)

    def test_delete_accounts(self):
        self._answers((200, {}, {}), (404, {}, {}), (400, {}, {}))
        images = cache.ImageCache(self.controller)
        registry = mock.Mock(project_id='p', uuid='u1')
        images.forget(registry)
        self.assertEqual(
            ('https://c.example.com/v1/projects/p/accounts/zun?id_prefix=u1.',
             'DELETE'), self.session.request.call_args[0])
        images.forget(registry)
        self.assertRaises(exception.ZunException, images.forget, registry)


class DriverTest(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.image_stub = mock.Mock()
        self.container = mock.Mock(uuid='u', image='ghcr.io/org/app:v1',
                                   registry_id=None, project_id='p')
        p = mock.patch.object(cri_driver.image_guard, 'pulling')
        self.pulling = p.start()
        self.pulling.return_value.__exit__.return_value = None
        self.addCleanup(p.stop)

    def _request(self):
        return self.driver.image_stub.PullImage.call_args[0][0]

    def test_off_by_default(self):
        self.assertIsNone(cache.get())
        self.assertEqual('ghcr.io/org/app:v1', self.driver._pull_image(
            self.context, self.container))
        self.assertEqual('ghcr.io/org/app:v1', self._request().image.image)
        self.pulling.assert_called_once_with(self.driver, 'p',
                                             'ghcr.io/org/app:v1')

    def _with_cache(self):
        zun.conf.CONF.set_override('controller_url', 'https://c.example.com',
                                   group='image_cache')
        images = mock.MagicMock()
        p = mock.patch.object(cache, '_cache', images)
        p.start()
        self.addCleanup(p.stop)
        return images.locate

    def test_by_what_was_found(self):
        ref = 'harbor.example.com/%s@%s' % (REPO, D1)
        self._with_cache().return_value.__enter__.return_value = cache.Found(
            ref, 'harbor.example.com', 'robot$zun', 'pw', size=len)
        self.assertEqual(ref, self.driver._pull_image(
            self.context, self.container))
        self.pulling.assert_called_once_with(self.driver, 'p', ref, len,
                                             room=None)
        request = self._request()
        self.assertEqual(
            (ref, 'robot$zun', 'https://harbor.example.com'),
            (request.image.image, request.auth.username,
             request.auth.server_address))

    def test_failures(self):
        locate = self._with_cache()
        locate.side_effect = exception.ImageNotFound(image='x')
        self.assertRaises(exception.ImageNotFound, self.driver._pull_image,
                          self.context, self.container)
        locate.side_effect = exception.ZunException('not available')
        e = self.assertRaises(
            exception.ZunException, self.driver._pull_image, self.context,
            self.container)
        self.assertIn('failed to pull image ghcr.io/org/app:v1', str(e))
        # Already in words for the tenant.
        locate.side_effect = None
        self.pulling.side_effect = exception.NoRoomForImage()
        self.assertRaises(exception.NoRoomForImage, self.driver._pull_image,
                          self.context, self.container)


class VerifyTest(base.TestCase):
    """What the controller and Harbor are verified with."""

    def _file(self, text):
        path = self.useFixture(fixtures.TempDir()).path + '/ca.pem'
        with open(path, 'w') as f:
            f.write(text)
        return path

    def test_the_system_alone_without_a_cafile(self):
        self.assertIs(True, cache.verify())

    def test_a_cafile_is_trusted_besides_the_system(self):
        # The controller can have a certificate of an internal CA, and Harbor
        # a public one: both have to verify.
        system = self._file('SYSTEM\n')
        self.useFixture(fixtures.EnvironmentVariable(
            'REQUESTS_CA_BUNDLE', system))
        self.config(cafile=self._file('INTERNAL'), group='image_cache')
        with open(cache.verify()) as f:
            self.assertEqual('SYSTEM\nINTERNAL\n', f.read())

    def test_a_changed_cafile_is_read_again(self):
        self.useFixture(fixtures.EnvironmentVariable(
            'REQUESTS_CA_BUNDLE', self._file('SYSTEM\n')))
        path = self._file('ONE\n')
        self.config(cafile=path, group='image_cache')
        first = cache.verify()
        self.assertEqual(first, cache.verify())
        with open(path, 'w') as f:
            f.write('TWO, LONGER\n')
        with open(cache.verify()) as f:
            self.assertEqual('SYSTEM\nTWO, LONGER\n', f.read())
