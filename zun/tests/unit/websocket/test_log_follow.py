# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""A CRI container's output is followed in its log file.

Measured on the testbed before this: `docker logs -f` of a container on a
CRI host printed a byte 0x01 or 0x02 before every line, stderr on stdout,
and `docker run` without -d was answered 500 because the runtime's stream
does not exist before the start.
"""

import os
import tempfile

from zun.tests import base
from zun.websocket import log_follow

STAMP = b'2026-12-21T03:00:00.000000000Z '


class LogFollowTest(base.TestCase):

    def setUp(self):
        super(LogFollowTest, self).setUp()
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, 'u-1.log')

    def _write(self, data, mode='ab'):
        with open(self.path, mode) as fd:
            fd.write(data)

    def test_url_round_trip(self):
        url = log_follow.url('u-1', 42, stdout=True, stderr=False)
        self.assertEqual(('u-1', 42, True, False), log_follow.parse(url))
        self.assertIsNone(log_follow.parse('http://127.0.0.1:1/attach/x'))
        self.assertIsNone(log_follow.parse(None))

    def test_nothing_before_the_container_starts(self):
        follower = log_follow.Follower(self.path)
        self.assertEqual([], follower.read())
        self._write(STAMP + b'stdout F first\n')
        self.assertEqual([b'first\n'], follower.read())

    def test_output_as_written_and_no_channel_marks(self):
        self._write(STAMP + b'stdout F tick\n' + STAMP + b'stderr F tock\n')
        follower = log_follow.Follower(self.path)
        self.assertEqual([b'tick\n', b'tock\n'], follower.read())
        self.assertEqual([], follower.read())

    def test_only_the_stream_asked_for(self):
        self._write(STAMP + b'stdout F tick\n' + STAMP + b'stderr F tock\n')
        follower = log_follow.Follower(self.path, stdout=False)
        self.assertEqual([b'tock\n'], follower.read())

    def test_an_earlier_run_is_not_said_again(self):
        self._write(STAMP + b'stdout F old\n')
        follower = log_follow.Follower(self.path,
                                       offset=log_follow.size(self.path))
        self._write(STAMP + b'stdout F new\n')
        self.assertEqual([b'new\n'], follower.read())

    def test_half_a_record_waits_for_the_rest(self):
        follower = log_follow.Follower(self.path)
        self._write(STAMP + b'stdout F hel')
        self.assertEqual([], follower.read())
        self._write(b'lo\n')
        self.assertEqual([b'hello\n'], follower.read())

    def test_part_of_a_line_has_no_newline_of_its_own(self):
        self._write(STAMP + b'stdout P pro' + b'\n' +
                    STAMP + b'stdout F mpt\n')
        follower = log_follow.Follower(self.path)
        self.assertEqual([b'pro', b'mpt\n'], follower.read())

    def test_goes_on_in_the_new_file_after_a_rotation(self):
        self._write(STAMP + b'stdout F one\n')
        follower = log_follow.Follower(self.path)
        self.assertEqual([b'one\n'], follower.read())
        self._write(STAMP + b'stdout F two\n')
        os.rename(self.path, self.path + '.1')
        self._write(STAMP + b'stdout F three\n', mode='wb')
        self.assertEqual([b'two\n'], follower.read())
        self.assertEqual([b'three\n'], follower.read())
