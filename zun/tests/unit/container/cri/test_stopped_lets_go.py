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

"""A stopped container's sandbox is put away so its volumes can be let go.

The sandbox is a virtual machine that outlives its container, with the
volume plugged into it. The next start makes another.
"""

from unittest import mock

import grpc

from zun.container.cri import driver as cri_driver
from zun.container.docker import driver as docker_driver
from zun.criapi import api_pb2
from zun.tests import base


class _NotFound(grpc.RpcError):
    def code(self):
        return grpc.StatusCode.NOT_FOUND

    def details(self):
        return 'not found'


class TestPutAway(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.container = mock.Mock(uuid='c-uuid', container_id='cid')

    def test_the_driver_says_it_lets_them_go(self):
        self.assertTrue(cri_driver.CriDriver.releases_volumes_of_stopped)

    def test_and_that_the_machine_goes_on_without_the_container(self):
        self.assertTrue(cri_driver.CriDriver.machine_outlives_container)
        self.assertFalse(
            docker_driver.DockerDriver.machine_outlives_container)

    def test_the_sandbox_is_stopped_and_not_removed(self):
        # Removed, it would take what the container wrote with it.
        with mock.patch.object(self.driver, '_sandbox_of',
                               return_value='sb'):
            self.driver.part_from_volumes(self.context, self.container)

        request = self.driver.runtime_stub.StopPodSandbox.call_args[0][0]
        self.assertEqual('sb', request.pod_sandbox_id)
        self.driver.runtime_stub.RemovePodSandbox.assert_not_called()

    def test_one_already_gone_has_nothing_plugged_in(self):
        self.driver.runtime_stub.StopPodSandbox.side_effect = _NotFound()
        with mock.patch.object(self.driver, '_sandbox_of',
                               return_value='sb'):
            self.driver.part_from_volumes(self.context, self.container)

    def test_one_stopped_is_not_stopped_again(self):
        """The runtime takes its network down each time: 1.6 seconds."""
        stop = self.driver.runtime_stub.StopPodSandbox
        with mock.patch.object(self.driver, '_sandbox_of',
                               return_value='sb'):
            stop.side_effect = RuntimeError()
            self.assertRaises(RuntimeError, self.driver.part_from_volumes,
                              self.context, self.container)
            stop.side_effect = None
            self.driver.part_from_volumes(self.context, self.container)
            self.driver.part_from_volumes(self.context, self.container)
        self.driver._stop_sandbox('sb')
        self.assertEqual(2, stop.call_count)

        self.driver._stop_sandbox('another')
        self.assertEqual(3, stop.call_count)

        self.driver._remove_sandbox('sb')
        self.assertEqual({'another'}, self.driver._sandboxes_stopped)

    def test_one_that_would_not_stop_is_said(self):
        self.driver.runtime_stub.StopPodSandbox.side_effect = RuntimeError()
        with mock.patch.object(self.driver, '_sandbox_of',
                               return_value='sb'):
            self.assertRaises(RuntimeError, self.driver.part_from_volumes,
                              self.context, self.container)


class TestStartedAgain(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.container = mock.Mock(uuid='c-uuid', container_id='cid',
                                   status_reason=None)
        for name in ('_sandbox_is_behind', '_left_for_the_start'):
            p = mock.patch.object(self.driver, name, return_value=False)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(self.driver, '_move_to_a_new_sandbox')
        self.move = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(self.driver, '_sandbox_of', return_value='sb')
        p.start()
        self.addCleanup(p.stop)

    def _sandbox(self, state):
        self.driver.runtime_stub.PodSandboxStatus.return_value = mock.Mock(
            status=mock.Mock(state=state))

    def test_in_a_new_sandbox_when_its_own_was_put_away(self):
        self._sandbox(api_pb2.SANDBOX_NOTREADY)

        self.driver.start(self.context, self.container)

        self.move.assert_called_once_with(self.context, self.container)

    def test_in_its_own_while_that_runs(self):
        self._sandbox(api_pb2.SANDBOX_READY)

        self.driver.start(self.context, self.container)

        self.move.assert_not_called()
