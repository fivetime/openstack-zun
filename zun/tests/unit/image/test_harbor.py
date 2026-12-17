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

import hashlib
import http.server
import json
import threading
from urllib import parse

from zun.common import exception
from zun.image import harbor
from zun.tests import base

AMD, ARM, ARM7, ATTEST = ('sha256:' + c * 64 for c in 'abcd')
REPO = 'cache-1/ghcr.io/org/app'


def _entry(digest, architecture, os='linux', variant=None):
    platform = {'os': os, 'architecture': architecture}
    if variant:
        platform['variant'] = variant
    return {'digest': digest, 'platform': platform}


class HarborClientTest(base.BaseTestCase):
    """Against a real HTTP server, for what goes over the wire."""

    def setUp(self):
        super().setUp()
        self.answers = {}
        self.asked = asked = []
        answers = self.answers

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append((self.path, self.headers.get('Authorization')))
                status, body = 404, b'{}'
                if self.path.startswith('/service/token'):
                    status, body = answers.get('token',
                                               (200, b'{"token": "tok"}'))
                elif self.path in answers:
                    status, body = answers[self.path]
                self.send_response(status)
                if status == 302:
                    self.send_header('Location', '/elsewhere')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.client = harbor.HarborClient(
            'http://127.0.0.1:%d' % server.server_port, 'robot$zun', 'pw')

    def _manifest(self, value, reference='1', status=200):
        body = json.dumps(value).encode()
        self.answers['/v2/%s/manifests/%s' % (REPO, reference)] = (
            status, body)
        return 'sha256:' + hashlib.sha256(body).hexdigest()

    def test_index(self):
        self._manifest({'manifests': [
            _entry(ATTEST, 'unknown', os='unknown'),
            _entry(ARM7, 'arm', variant='v7'), _entry(ARM, 'arm64'),
            _entry(AMD, 'amd64')]})
        self.assertEqual(AMD, self.client.platform_digest(REPO, '1', 'amd64'))
        self.assertEqual(ARM, self.client.platform_digest(
            REPO, '1', 'arm64', 'v8'))
        self.assertRaises(exception.ImageNotFound,
                          self.client.platform_digest, REPO, '1', 's390x')
        path, auth = self.asked[0]
        self.assertEqual({'service': ['harbor-registry'],
                          'scope': ['repository:%s:pull' % REPO]},
                         parse.parse_qs(parse.urlparse(path).query))
        self.assertTrue(auth.startswith('Basic '))
        self.assertEqual('Bearer tok', self.asked[1][1])

    def test_size(self):
        digest = self._manifest({'config': {'size': 5}, 'layers': [
            {'size': 100}, {'size': 20}, {'size': -90}]}, AMD)
        self.assertEqual(120, self.client.size(REPO, AMD))
        self.assertNotEqual(AMD, digest)
        for bad in ({'manifests': []}, {'layers': [{}]}, {'layers': 1}):
            self._manifest(bad, AMD)
            self.assertRaises(exception.ImageNotFound, self.client.size,
                              REPO, AMD)

    def test_variant(self):
        self._manifest({'manifests': [
            _entry(AMD, 'arm', variant='v6'),
            _entry(ARM7, 'arm', variant='v7')]})
        self.assertEqual(ARM7, self.client.platform_digest(
            REPO, '1', 'arm', 'v7'))

    def test_single_manifest(self):
        digest = self._manifest({'config': {}, 'layers': []})
        self.assertEqual(digest,
                         self.client.platform_digest(REPO, '1', 'amd64'))

    def test_by_digest(self):
        self._manifest({'manifests': [_entry(AMD, 'amd64')]}, reference=ARM)
        self.assertEqual(AMD, self.client.platform_digest(REPO, ARM, 'amd64'))

    def test_schema_1(self):
        self._manifest({'schemaVersion': 1, 'fsLayers': []})
        self.assertRaises(exception.ImageNotFound,
                          self.client.platform_digest, REPO, '1', 'amd64')

    def test_not_there_or_not_allowed(self):
        for status in (401, 403, 404):
            self._manifest({}, status=status)
            self.assertRaises(exception.ImageNotFound,
                              self.client.platform_digest, REPO, '1', 'amd64')

    def test_failures_do_not_say_the_image_is_missing(self):
        def check():
            e = self.assertRaises(
                exception.ZunException, self.client.platform_digest, REPO,
                '1', 'amd64')
            self.assertNotIsInstance(e, exception.ImageNotFound)
            self.assertNotIn('127.0.0.1', str(e))

        for status in (302, 429, 500, 502):
            self._manifest({}, status=status)
            check()
        self.assertNotIn('/elsewhere', [path for path, _a in self.asked])
        self._manifest([])
        check()
        self._manifest({'config': 'x' * harbor._MAX_BODY})
        check()
        self.answers['token'] = (401, b'{}')
        check()
        self.client._url = 'http://127.0.0.1:1'
        check()

    def test_keep(self):
        """Every blob is read through Harbor: only that has it store them.

        A node that had the layers asks for the manifest alone, and Harbor
        then waits for layers nobody fetches and stores nothing (measured
        2026-12-17 with docker).
        """
        config, one, two = ('sha256:' + c * 64 for c in '123')
        digest = self._manifest({'config': {'digest': config}, 'layers': [
            {'digest': one}, {'digest': two}]}, AMD)
        blobs = ['/v2/%s/blobs/%s' % (REPO, d) for d in (config, one, two)]
        for path in blobs:
            # Larger than any answer that is kept: these are not kept.
            self.answers[path] = (200, b'x' * (harbor._MAX_BODY + 1))
        self.client.keep(REPO, AMD)
        asked = [(path, auth) for path, auth in self.asked
                 if not path.startswith('/service/token')]
        self.assertEqual(
            [('/v2/%s/manifests/%s' % (REPO, AMD), 'Bearer tok')] +
            [(path, 'Bearer tok') for path in blobs], asked)
        self.assertNotEqual(AMD, digest)
        del self.answers[blobs[1]]
        self.assertRaises(exception.ImageNotFound, self.client.keep, REPO,
                          AMD)
        self.assertRaises(exception.ImageNotFound, self.client.keep, REPO,
                          ARM)

    def test_is_cached(self):
        path = ('/api/v2.0/projects/cache-1/repositories/'
                'ghcr.io%252Forg%252Fapp/artifacts/' + AMD)
        args = ('cache-1', 'ghcr.io/org/app', AMD)
        self.assertFalse(self.client.is_cached(*args))
        self.answers[path] = (200, b'{}')
        self.assertTrue(self.client.is_cached(*args))
        self.answers[path] = (403, b'{}')
        self.assertRaises(exception.ZunException, self.client.is_cached,
                          *args)
        # Never through /v2/, which would go and get it.
        self.assertEqual({path}, {asked for asked, _a in self.asked})
