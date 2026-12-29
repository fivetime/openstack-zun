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

"""An exec, by the runtime's own stream, of what cannot be run."""

import json
from unittest import mock

from zun.container.cri import driver as cri_driver
from zun import objects
from zun.tests import base
from zun.websocket import channel
from zun.websocket import exec_stream

# As containerd 2 sent them of Kata 4.5.0 on 2026-12-29, shortened.
SAID = ('Internal error occurred: error executing command in container: '
        'failed to exec in container: failed to start exec "10a0": '
        'Others("failed to handle message handler TaskRequest\\n\\nCaused by:'
        '\\n    0: start process\\n    4: rpc status: Status { code: '
        'INTERNAL, message: \\"%s\\\\n\\\\nStack backtrace:\\\\n   0: '
        '<unknown>')
DENIED = SAID % 'exec: \\\\\\"/etc/passwd\\\\\\": permission denied'
MISSING = SAID % 'the file /nope was not found: no such file or directory'


class TestAProgramTheRuntimeRefuses(base.TestCase):

    def _told(self, status, **target):
        stream = exec_stream.CriExecStream(
            {'target': dict({'kind': 'cri', 'url': 'http://x'}, **target)})
        return stream._in_words(status)

    def _code(self, frame):
        self.assertTrue(channel.is_status(frame))
        return json.loads(frame[1:])['details']['causes'][0]['message']

    def test_it_ends_as_docker_ends_it(self):
        for said, code, words in (
                (DENIED, '126', b'exec: "/etc/passwd": permission denied'),
                (MISSING, '127', b'exec: "/nope": executable file not found '
                                 b'in $PATH')):
            out, end = self._told(channel.failure(said), docker_words=True)

            self.assertEqual(channel.STDERR, out[0])
            self.assertEqual(
                b'OCI runtime exec failed: exec failed: unable to start '
                b'container process: ' + words + b'\r\n', out[1:])
            self.assertEqual(code, self._code(end))

    def test_any_other_ending_is_passed_on_as_it_came(self):
        for status in (channel.success(), channel.exit_code(126),
                       channel.failure('the node is on fire'),
                       channel.frame(channel.ERROR, b'not json'),
                       channel.frame(channel.ERROR, b'[]')):
            self.assertEqual([status], self._told(status, docker_words=True))

    def test_a_command_cannot_say_it_of_itself(self):
        """Its output is not a status, whatever is written there."""
        said = channel.frame(channel.STDERR, DENIED.encode())

        self.assertEqual([said], self._told(said, docker_words=True))

    def test_a_capsules_is_left_to_be_read_as_kubernetes_does(self):
        status = channel.failure(DENIED)

        self.assertEqual([status], self._told(status))

    def test_only_an_ordinary_containers_is_put_in_dockers_words(self):
        driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        with mock.patch.object(driver, '_streaming_exec_url',
                               return_value='http://u'):
            for tty in (False, True):
                for kind, said in ((objects.Container, True),
                                   (objects.CapsuleContainer, False)):
                    target = driver.execute_create_stream(
                        None, kind(uuid='u'), ['x'], False, tty=tty)
                    self.assertEqual(said, target.get('docker_words', False))


class TestTheSameOnADockerDaemon(base.TestCase):
    """dockerd writes the refusal into the stream, quoted once less."""

    def _refusal(self, message, workdir=None):
        refusal = exec_stream._Refusal(mock.Mock(), workdir=workdir)
        refusal.seen = (
            'Others("failed to handle message handler TaskRequest\\n\\n'
            'Caused by:\\n    0: start process\\n    4: rpc status: Status '
            '{ code: INTERNAL, message: \\"%s\\\\n\\\\nStack backtrace:'
            '\\\\n   0: <unknown>' % message).encode()
        return refusal

    def test_a_name_in_quotes_is_not_where_the_reason_ends(self):
        refusal = self._refusal(
            'exec: \\\\\\"/etc/passwd\\\\\\": permission denied')

        self.assertEqual('exec: "/etc/passwd": permission denied',
                         refusal.reason())
        self.assertEqual(126, refusal.code())

    def test_one_that_is_missing_is_said_as_docker_says_it(self):
        refusal = self._refusal(
            'the file /nope was not found: no such file or directory')

        self.assertEqual('exec: "/nope": executable file not found in $PATH',
                         refusal.reason())
        self.assertEqual(127, refusal.code())

    def test_any_other_reason_is_told_as_it_was(self):
        refusal = self._refusal('no such user')

        self.assertEqual('no such user', refusal.reason())
        self.assertEqual(126, refusal.code())
