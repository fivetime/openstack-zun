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

import json
import os

from zun.common import exception
from zun.image import naming
from zun.tests import base


class NamingTest(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        path = os.path.join(os.path.dirname(__file__), 'naming_vectors.json')
        with open(path) as f:
            self.vectors = json.load(f)
        self.where = (self.vectors['registry'], self.vectors['project'])

    def test_images(self):
        for case in self.vectors['images']:
            ref = case['input']
            if case.get('error'):
                self.assertRaises(exception.Invalid, naming.parse_image, ref)
                self.assertRaises(exception.Invalid, naming.rewrite, ref,
                                  *self.where)
                continue
            image, tag, digest = naming.parse_image(ref)
            self.assertEqual(
                (case['host'], case['repository'], case['tag'],
                 case['digest'], case['relay_path']),
                (image.host, image.repository, tag, digest,
                 image.relay_path))
            rewritten = naming.rewrite(ref, *self.where)
            self.assertEqual(case['rewritten'], rewritten)
            self.assertEqual(rewritten,
                             naming.rewrite(rewritten, *self.where))
            self.assertEqual(case['restored'],
                             naming.restore(rewritten, *self.where))

    def _check(self, cases, func, expected):
        for case in cases:
            if case.get('error'):
                self.assertRaises(exception.Invalid, func, case['input'])
            else:
                self.assertEqual(expected(case), func(case['input']))

    def test_relay_paths(self):
        self._check(self.vectors['relay_paths'], naming.parse_relay_path,
                    lambda c: (c['host'], c['repository']))

    def test_prefixes(self):
        self._check(self.vectors['prefixes'], naming.normalize_prefix,
                    lambda c: c['output'])

    def test_matches(self):
        for case in self.vectors['matches']:
            self.assertEqual(
                case['match'],
                naming.match_prefix(case['prefixes'], case['image']))

    def test_a_trailing_newline_is_no_part_of_a_name(self):
        for ref in ('nginx\n', 'nginx:1\n', 'ghcr.io/a/b@sha256:ab\n',
                    'a' * 64 + '\n', 'ghcr.io\n/a'):
            self.assertRaises(exception.Invalid, naming.parse_image, ref)
