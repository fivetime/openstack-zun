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

import json
import os
import shutil
import tempfile
import time

from zun.tests import base
from zun.websocket import channel
from zun.websocket import sizes

KEY = '6f1e2d3c-0000-4000-8000-aabbccddeeff'


class TestSizes(base.BaseTestCase):

    def setUp(self):
        super(TestSizes, self).setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)

    def test_what_is_told_is_what_is_read(self):
        self.assertIsNone(sizes.read(self.root, KEY))
        sizes.tell(self.root, KEY, 41, 133)
        self.assertEqual((41, 133), sizes.read(self.root, KEY))
        sizes.tell(self.root, KEY, 24, 80)
        self.assertEqual((24, 80), sizes.read(self.root, KEY))

    def test_a_key_that_is_not_an_id_names_no_file(self):
        for key in ('../x', 'a/b', '', None, 'x' * 80):
            self.assertRaises(ValueError, sizes.tell, self.root, key, 1, 1)
            self.assertIsNone(sizes.read(self.root, key))
        self.assertEqual([], os.listdir(self.root))

    def test_no_size_is_not_a_size(self):
        for height, width in ((0, 80), (24, 0), (-1, 5), ('a', 5)):
            self.assertRaises(ValueError, sizes.tell, self.root, KEY,
                              height, width)

    def test_a_file_that_says_something_else_is_no_size(self):
        with open(sizes.path(self.root, KEY), 'w') as out:
            out.write('nonsense')
        self.assertIsNone(sizes.read(self.root, KEY))

    def test_forgotten(self):
        sizes.tell(self.root, KEY, 41, 133)
        sizes.forget(self.root, KEY)
        sizes.forget(self.root, KEY)
        self.assertIsNone(sizes.read(self.root, KEY))

    def test_the_old_ones_are_swept_when_one_is_told(self):
        old = '11111111-0000-4000-8000-aabbccddeeff'
        sizes.tell(self.root, old, 1, 1)
        long_ago = time.time() - sizes.KEPT - 60
        os.utime(sizes.path(self.root, old), (long_ago, long_ago))
        sizes.tell(self.root, KEY, 2, 2)
        self.assertIsNone(sizes.read(self.root, old))
        self.assertEqual((2, 2), sizes.read(self.root, KEY))

    def test_the_frame_is_the_runtimes_resize(self):
        frame = sizes.frame(41, 133)
        self.assertEqual(channel.RESIZE, frame[0])
        self.assertEqual({'Height': 41, 'Width': 133},
                         json.loads(frame[1:]))
