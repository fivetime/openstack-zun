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
import tracemalloc
from unittest import mock

from zun.container.docker import utils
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

    def test_a_long_log_of_short_lines_is_not_held_as_lines(self):
        # Every line kept as an object of its own took twenty times what
        # it holds. Under a mock of the daemon's client: 5.5 MB in frames.
        frame = b'\x01\0\0\0\0\0\0\x0b' + b'x' * 10 + b'\n'
        body = frame * 500000
        docker = mock.Mock()
        docker._get.return_value = mock.Mock(content=body)
        docker._check_is_tty.return_value = False
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        found = utils.logs_apart(docker, 'cid', False, 'all', None)
        _now, peak = tracemalloc.get_traced_memory()
        self.assertEqual([['stdout', (b'x' * 10 + b'\n') * 500000]], found)
        self.assertLess(peak, 4 * 5500000)

    def test_a_long_log_does_not_take_its_square(self):
        # 20 MB in lines. Joined a line at a time, all that was before it
        # was copied for each of them.
        line = b'x' * 99 + b'\n'
        begun = time.monotonic()
        found = pieces.gathered(('stdout', line) for _i in range(200000))
        self.assertLess(time.monotonic() - begun, 5)
        self.assertEqual([['stdout', line * 200000]], found)
