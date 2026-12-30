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

"""A capsule whose containers will not run again gives back what it held.

A kubelet tears a pod's sandbox down when the pod finishes and keeps
its log files. Here the sandbox stayed until the capsule was deleted,
which for a pod of kubezun is an hour after it ended: a whole VM, its
volumes, its address and its share of the node, kept so that a log
file on the host could be read.
"""

from unittest import mock

from zun.common import consts
from zun.container.cri import driver as cri_driver
from zun.container import ended
from zun.tests import base


def _member(status=consts.STOPPED, detail='exit:0', policy=None, code=0):
    return mock.Mock(status=status, status_detail=detail,
                     restart_policy=policy or {'Name': 'no'},
                     exit_code=code, healthcheck={}, uuid='m')


def _capsule(members, status=consts.STOPPED, detail=None, sidecars=()):
    capsule = mock.Mock(status=status, status_detail=detail,
                        container_id='pod-1', uuid='c-1')
    capsule.containers = list(members)
    capsule.init_containers = list(sidecars)
    return capsule


class FinishedTest(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)

    def test_all_exited_and_none_to_come_back(self):
        self.assertTrue(self.driver.finished(
            _capsule([_member(), _member(detail='exit:7', code=7)])))

    def test_one_still_running_is_not(self):
        self.assertFalse(self.driver.finished(
            _capsule([_member(), _member(status=consts.RUNNING)])))

    def test_one_that_its_policy_brings_back_is_not(self):
        self.assertFalse(self.driver.finished(_capsule(
            [_member(policy={'Name': 'always'})])))
        self.assertFalse(self.driver.finished(_capsule(
            [_member(detail='exit:1', code=1,
                     policy={'Name': 'on-failure'})])))

    def test_one_its_owner_stopped_may_be_started_again(self):
        self.assertFalse(self.driver.finished(_capsule(
            [_member(detail=cri_driver.CriDriver.STOPPED_BY_OWNER)])))

    def test_one_with_no_word_of_how_it_ended_is_not(self):
        self.assertFalse(self.driver.finished(
            _capsule([_member(detail=None)])))

    def test_a_capsule_not_yet_said_stopped_is_not(self):
        self.assertFalse(self.driver.finished(
            _capsule([_member()], status=consts.RUNNING)))

    def test_a_capsule_of_no_containers_is_not(self):
        self.assertFalse(self.driver.finished(_capsule([])))

    def test_a_sidecar_still_running_is_waited_for(self):
        with mock.patch.object(ended, 'sidecars_of',
                               return_value=[_member(
                                   status=consts.RUNNING)]):
            self.assertFalse(self.driver.finished(_capsule([_member()])))

    def test_one_released_is_said_so(self):
        capsule = _capsule([_member()], detail=consts.CAPSULE_RELEASED)
        self.assertTrue(self.driver.is_released(capsule))
        self.assertFalse(self.driver.is_released(_capsule([_member()])))


class ReleaseTest(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        for name in ('_delete_sandbox', '_delete_neutron_ports',
                     '_release_shares', '_remove_files_of',
                     '_stop_in_pod_order', '_release_cgroup_of_no_sandbox'):
            patch = mock.patch.object(self.driver, name)
            setattr(self, name, patch.start())
            self.addCleanup(patch.stop)

    def test_the_sandbox_and_the_address_go_and_the_logs_stay(self):
        capsule = _capsule([_member()])

        self.driver.release_finished(mock.sentinel.context, capsule)

        self._delete_sandbox.assert_called_once_with(
            mock.sentinel.context, capsule, 'pod-1')
        self._delete_neutron_ports.assert_called_once_with(
            mock.sentinel.context, capsule)
        self._release_shares.assert_called_once_with(capsule)
        self._remove_files_of.assert_not_called()

    def test_a_delete_after_it_does_not_take_them_down_again(self):
        capsule = _capsule([_member()], detail=consts.CAPSULE_RELEASED)

        self.driver.delete_capsule(mock.sentinel.context, capsule, False)

        self._delete_sandbox.assert_not_called()
        self._delete_neutron_ports.assert_not_called()
        self._stop_in_pod_order.assert_not_called()
        self._remove_files_of.assert_called_once_with(capsule)

    def test_a_delete_of_one_not_released_is_as_it_was(self):
        capsule = _capsule([_member()])

        self.driver.delete_capsule(mock.sentinel.context, capsule, False)

        self._delete_sandbox.assert_called_once()
        self._delete_neutron_ports.assert_called_once()

    def test_one_with_no_sandbox_and_its_ports_still_gives_them_back(self):
        # Taken from a host without power and written off: its sandbox is
        # gone and its ports were kept for it.
        capsule = _capsule([_member()], status=consts.ERROR)
        capsule.container_id = None

        self.driver.delete_capsule(mock.sentinel.context, capsule, False)

        self._delete_sandbox.assert_not_called()
        self._delete_neutron_ports.assert_called_once_with(
            mock.sentinel.context, capsule)

    def test_the_sweep_leaves_one_released_alone(self):
        capsule = _capsule([_member()], detail=consts.CAPSULE_RELEASED)

        with mock.patch.object(self.driver, '_show_container') as show:
            self.driver.update_containers_states(
                mock.sentinel.context, [capsule], mock.Mock())

        show.assert_not_called()
        capsule.save.assert_not_called()
