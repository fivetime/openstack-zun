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

"""A copy to or from a container that is not running is refused, with why.

This driver copies with tar inside the container, so there is nothing
to copy with once it has stopped. The runtime's refusal of the exec
reached the caller as it came: an error of ours, logged with its stack,
and `docker cp` said "Internal Server Error" (testbed, 2026-12-24).
"""

from unittest import mock

import grpc

from zun.common import exception
from zun.container.cri import driver as cri_driver
from zun.tests import base


class _Exited(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNKNOWN

    def details(self):
        return ('failed to exec in container: container is in '
                'CONTAINER_EXITED state')


class _Other(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.UNAVAILABLE

    def details(self):
        return 'the runtime is away'


class TestCopyNeedsItRunning(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.container = mock.Mock(uuid='u-1', container_id='c-1')

    def _stopped(self):
        self.driver.runtime_stub.ExecSync.side_effect = _Exited()

    def test_reading_from_one_that_stopped_is_a_conflict(self):
        self._stopped()

        e = self.assertRaises(exception.Conflict, self.driver.get_archive,
                              {}, self.container, '/root/f')

        self.assertIn('not running', str(e))
        self.assertIn('u-1', str(e))

    def test_the_refusal_does_not_carry_the_runtime_s_own(self):
        """What travels with it is shown to whoever asked.

        The runtime's sentence went out in the reply beside this one, and
        the gateway, finding it, passed that on in place of the reason
        (testbed, 2026-12-24).
        """
        self._stopped()

        e = self.assertRaises(exception.Conflict, self.driver.get_archive,
                              {}, self.container, '/root/f')

        self.assertIsNone(e.__context__)

    def test_writing_to_one_that_stopped_is_a_conflict(self):
        self._stopped()

        self.assertRaises(exception.Conflict, self.driver.put_archive,
                          {}, self.container, '/root', b'TAR')

    def test_any_other_failure_of_the_runtime_stays_what_it_was(self):
        self.driver.runtime_stub.ExecSync.side_effect = _Other()

        self.assertRaises(grpc.RpcError, self.driver.get_archive,
                          {}, self.container, '/root/f')
