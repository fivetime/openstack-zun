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

"""What a container wrote, with what it wrote to each stream told apart.

The logs were answered as one text: a client reading them could not put
standard error where its user had sent it, so `docker logs c 2>/dev/null`
hid nothing and `docker logs c > out` kept the warnings with the output.
Both runtimes know which stream each piece was written to -- the daemon
frames them, the CRI log names one on every line -- and it was dropped
on the way. Asked for apart (1.78), the answer is the pieces in the order
they were written, each with its stream. Asked as before, it is the text
it was, to the byte.
"""

import struct
import tempfile
from unittest import mock

import zun.conf
from zun.container.cri import driver as cri_driver
from zun.container.cri import logfiles
from zun.container.docker import utils as docker_utils
from zun.tests import base

CONF = zun.conf.CONF
UUID = '00000000-0000-4000-8000-000000000001'


def _frame(stream, data):
    return struct.pack('>BxxxL', stream, len(data)) + data


class TestTheDaemonsFrames(base.TestCase):

    def _docker(self, body, tty=False):
        docker = mock.Mock()
        docker._get.return_value = mock.Mock(content=body)
        docker._check_is_tty.return_value = tty
        return docker

    def test_each_piece_keeps_its_stream_and_its_place(self):
        docker = self._docker(_frame(1, b'one\n') + _frame(2, b'oops\n') +
                              _frame(2, b'again\n') + _frame(1, b'two\n'))

        apart = docker_utils.logs_apart(docker, 'c1', False, 'all', None)

        self.assertEqual([['stdout', b'one\n'], ['stderr', b'oops\nagain\n'],
                          ['stdout', b'two\n']], apart)

    def test_the_daemon_is_asked_what_it_was_asked_before(self):
        docker = self._docker(b'')

        self.assertEqual(
            [], docker_utils.logs_apart(docker, 'c1', True, 5, 1700000000))

        params = docker._get.call_args[1]['params']
        self.assertEqual({'stdout': 1, 'stderr': 1, 'follow': 0,
                          'timestamps': 1, 'tail': 5, 'since': 1700000000},
                         params)
        docker._raise_for_status.assert_called_once_with(
            docker._get.return_value)

    def test_a_terminal_has_one_stream(self):
        docker = self._docker(b'typed and printed\r\n', tty=True)

        self.assertEqual(
            [['stdout', b'typed and printed\r\n']],
            docker_utils.logs_apart(docker, 'c1', False, 'all', None))

    def test_a_frame_cut_short_is_given_as_far_as_it_goes(self):
        docker = self._docker(_frame(1, b'whole\n') +
                              struct.pack('>BxxxL', 2, 50) + b'cut')

        self.assertEqual(
            [['stdout', b'whole\n'], ['stderr', b'cut']],
            docker_utils.logs_apart(docker, 'c1', False, 'all', None))


class TestTheLogFile(base.TestCase):

    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(__import__('shutil').rmtree, self.root, True)
        self.config(cri_log_root=self.root)
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.container = mock.Mock(uuid=UUID)
        with open(logfiles.current(self.root, UUID), 'wb') as log:
            log.write(
                b'2026-12-25T10:00:00.000000001Z stdout F one\n'
                b'2026-12-25T10:00:00.000000002Z stderr F oops\n'
                b'2026-12-25T10:00:00.000000003Z stderr P aga\n'
                b'2026-12-25T10:00:00.000000004Z stderr F in\n'
                b'2026-12-25T10:00:00.000000005Z stdout F two\n')

    def test_each_line_keeps_its_stream_and_its_place(self):
        apart = self.driver.show_logs(None, self.container, apart=True)

        self.assertEqual([['stdout', b'one\n'], ['stderr', b'oops\nagain\n'],
                          ['stdout', b'two\n']], apart)

    def test_the_last_lines_are_the_last_of_both(self):
        apart = self.driver.show_logs(None, self.container, apart=True,
                                      tail=2, timestamps=True)

        self.assertEqual(
            [['stderr', b'2026-12-25T10:00:00.000000004Z again\n'],
             ['stdout', b'2026-12-25T10:00:00.000000005Z two\n']], apart)

    def test_asked_as_before_it_is_the_text_it_was(self):
        self.assertEqual(b'one\noops\nagain\ntwo\n',
                         self.driver.show_logs(None, self.container))
        self.assertEqual(b'oops\nagain\n',
                         self.driver.show_logs(None, self.container,
                                               stdout=False))

    def test_one_that_wrote_nothing_has_no_pieces(self):
        quiet = mock.Mock(uuid='00000000-0000-4000-8000-000000000002')

        self.assertEqual([], self.driver.show_logs(None, quiet, apart=True))
