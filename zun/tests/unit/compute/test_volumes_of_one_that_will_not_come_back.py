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

"""A container its restart policy will not bring back lets go of its volume.

A container with a restart policy that ended by itself kept its volume:
dockerd brings such a one back without a word, and the volume could not
be attached first. Under the CRI driver it is this service that brings
it back, and it knows when it will not -- `on-failure` after a clean
exit, or with its retries spent. Such a container held its volume until
it was deleted, since a stop of a stopped container never gets here
(FORK.md, 2026-12-22).
"""

from unittest import mock

from zun.common import consts
from zun.compute import manager
import zun.conf
from zun.container.cri import driver as cri_driver
from zun import objects
from zun.tests import base
from zun.tests.unit.container.fake_driver import FakeDriver
from zun.tests.unit.db import utils


def _cri(policy, code=0, restarts=0, detail=None):
    container = mock.Mock(
        restart_policy=policy, exit_code=code, status_detail=detail,
        healthcheck={'k8s_probe_state': {'restarts': restarts}})
    driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
    return driver.brings_back(container)


class TestWhatTheCriDriverBringsBack(base.TestCase):

    def test_not_one_with_no_policy(self):
        self.assertFalse(_cri({}))
        self.assertFalse(_cri({'Name': 'no'}))

    def test_one_that_is_always_restarted(self):
        self.assertTrue(_cri({'Name': 'always'}))
        self.assertTrue(_cri({'Name': 'unless-stopped'}, code=3))

    def test_not_one_its_owner_stopped(self):
        self.assertFalse(_cri({'Name': 'always'}, detail='stopped'))

    def test_on_failure_one_that_failed(self):
        self.assertTrue(_cri({'Name': 'on-failure'}, code=1))
        self.assertTrue(_cri({'Name': 'on-failure',
                              'MaximumRetryCount': 3}, code=1, restarts=2))

    def test_on_failure_not_one_that_ended_well(self):
        self.assertFalse(_cri({'Name': 'on-failure'}, code=0))

    def test_on_failure_not_one_with_its_retries_spent(self):
        self.assertFalse(_cri({'Name': 'on-failure',
                               'MaximumRetryCount': '3'}, code=1,
                              restarts=3))

    def test_on_failure_one_whose_code_is_not_known_keeps_its_volume(self):
        self.assertTrue(_cri({'Name': 'on-failure'}, code=None))


class TestTheManagerAsksTheDriver(base.TestCase):

    def setUp(self):
        super().setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        zun.conf.CONF.set_override('capsule_driver', 'fake')
        p = mock.patch('zun.scheduler.client.report.SchedulerReportClient')
        p.start()
        self.addCleanup(p.stop)
        self.manager = manager.Manager()
        self.container = objects.Container(
            self.context, **utils.get_test_container(
                status=consts.STOPPED,
                restart_policy={'Name': 'on-failure',
                                'MaximumRetryCount': '3'}))

    def _exited(self, brings_back=None):
        patches = [
            mock.patch.object(self.manager, '_fresh_record',
                              return_value=self.container),
            mock.patch.object(self.manager, '_release_volumes_of_stopped')]
        if brings_back is not None:
            patches.append(mock.patch.object(
                FakeDriver, 'brings_back', create=True,
                return_value=brings_back))
        started = [p.start() for p in patches]
        self.addCleanup(lambda: [p.stop() for p in patches])
        again = self.manager._release_after_exit(self.context,
                                                 self.container.uuid)
        return started[1], again

    def test_a_driver_that_does_not_say_is_taken_to_bring_it_back(self):
        released, again = self._exited()

        released.assert_not_called()
        self.assertIs(True, again)

    def test_one_the_driver_will_bring_back_keeps_its_volume(self):
        released, again = self._exited(brings_back=True)

        released.assert_not_called()
        self.assertIs(True, again)

    def test_one_the_driver_will_not_bring_back_lets_go(self):
        released, again = self._exited(brings_back=False)

        released.assert_called_once_with(self.context, self.container)
        self.assertIsNot(True, again)


class TestOneThatWasKilledLetsGoAtOnce(base.TestCase):
    """As one that was stopped does.

    Production, 2027-01-02: killed, a container was one that had ended by
    itself, whose volume is let go when the node next looks at what runs
    on it -- up to a minute later, in which another container was
    refused the volume.
    """

    def setUp(self):
        super().setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        zun.conf.CONF.set_override('capsule_driver', 'fake')
        p = mock.patch('zun.scheduler.client.report.SchedulerReportClient')
        p.start()
        self.addCleanup(p.stop)
        self.manager = manager.Manager()
        self.container = objects.Container(
            self.context, **utils.get_test_container(status=consts.RUNNING))

    def _killed(self, ends, policy=None):
        self.container.restart_policy = policy or {}

        def kill(context, container, signal):
            if ends:
                container.status = consts.STOPPED
            return container

        with mock.patch.object(FakeDriver, 'kill', side_effect=kill), \
                mock.patch.object(objects.Container, 'save'), \
                mock.patch.object(manager.notifications, 'lifecycle'), \
                mock.patch.object(objects.ContainerActionEvent,
                                  'event_start'), \
                mock.patch.object(objects.ContainerActionEvent,
                                  'event_finish'), \
                mock.patch.object(self.manager,
                                  '_release_volumes_of_stopped') as released:
            self.manager._do_container_kill(self.context, self.container,
                                            'SIGKILL')
        return released

    def test_one_the_kill_ended(self):
        self._killed(ends=True).assert_called_once_with(self.context,
                                                        self.container)

    def test_not_one_that_took_the_signal_and_runs_on(self):
        self._killed(ends=False).assert_not_called()

    def test_one_with_a_restart_policy_too(self):
        # A kill that ended it is its owner's, as a stop is: dockerd lets
        # the next exit be the last whatever the policy (moby,
        # daemon/kill.go), and the CRI driver marks it stopped by its
        # owner. Held back for the policy's sake, the volume of a killed
        # `always` container was no other's until it was deleted.
        self._killed(ends=True, policy={'Name': 'always'}
                     ).assert_called_once_with(self.context, self.container)


class TestOneThatMayComeBackIsLookedAtAgain(base.TestCase):
    """It may be found stopped twice running with a whole life between."""

    def setUp(self):
        super().setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        zun.conf.CONF.set_override('capsule_driver', 'fake')
        p = mock.patch('zun.scheduler.client.report.SchedulerReportClient')
        p.start()
        self.addCleanup(p.stop)
        self.manager = manager.Manager()
        p = mock.patch.object(manager.utils, 'spawn_worker',
                              side_effect=lambda f, *a: f(*a))
        p.start()
        self.addCleanup(p.stop)
        self.stopped = [mock.Mock(uuid='was', status=consts.STOPPED)]

    def _look(self, again):
        with mock.patch.object(self.manager, '_release_after_exit',
                               return_value=again) as m:
            self.manager._release_those_found_stopped(self.context,
                                                      self.stopped)
        return m.call_count

    def test_until_it_is_known_not_to(self):
        self.assertEqual(1, self._look(True))
        self.assertEqual(1, self._look(True))
        self.assertEqual(1, self._look(None))
        self.assertEqual(0, self._look(None))
