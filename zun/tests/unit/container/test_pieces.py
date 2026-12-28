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

import time

from zun.container import pieces
from zun.tests import base


class TestGathered(base.TestCase):

    def test_neighbours_are_joined(self):
        self.assertEqual(
            [['stdout', b'ab'], ['stderr', b'c'], ['stdout', b'd']],
            pieces.gathered([('stdout', b'a'), ('stdout', b'b'),
                             ('stderr', b''), ('stderr', b'c'),
                             ('stdout', b'd')]))
        self.assertEqual([], pieces.gathered([]))

    def test_a_long_log_does_not_take_its_square(self):
        # 20 MB in lines. Joined a line at a time, all that was before it
        # was copied for each of them.
        line = b'x' * 99 + b'\n'
        begun = time.monotonic()
        found = pieces.gathered(('stdout', line) for _i in range(200000))
        self.assertLess(time.monotonic() - begun, 5)
        self.assertEqual([['stdout', line * 200000]], found)
