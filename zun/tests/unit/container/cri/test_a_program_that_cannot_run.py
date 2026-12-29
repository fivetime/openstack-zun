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

"""An exec of something that is there and cannot be run, or is not there."""

from unittest import mock

import grpc

from zun.container.cri import driver as cri_driver
from zun.tests import base


class _Refused(grpc.RpcError):
    def __init__(self, details):
        self._details = details

    def details(self):
        return self._details


class TestAProgramThatCannotRun(base.TestCase):

    def _exec(self, details):
        driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        with mock.patch.object(driver, '_exec_in_container',
                               side_effect=_Refused(details)):
            return driver._exec_as_docker('cid', ['x'], 5)

    def test_one_that_may_not_be_run_is_dockers_126(self):
        for quote in ('"', '\\"', '\\\\\\"'):
            code, out, err = self._exec(
                'failed to exec in container: exec: %s/etc/passwd%s: '
                'permission denied' % (quote, quote))
            self.assertEqual((126, b''), (code, out))
            self.assertEqual(b'exec: "/etc/passwd": permission denied', err)

    def test_one_that_is_not_there_is_dockers_127(self):
        code, _out, err = self._exec(
            'the file /nope was not found: no such file or directory')
        self.assertEqual(127, code)
        self.assertIn(b'/nope', err)

    def test_anything_else_is_the_nodes_trouble(self):
        self.assertRaises(_Refused, self._exec,
                          'dial unix: permission denied')
