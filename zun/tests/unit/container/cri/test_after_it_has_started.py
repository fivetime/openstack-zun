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

"""What a container asked to be done once it has started is done.

The postStart of a pod: run as soon as the container is started, before
anything else is done with it and before the next one is made. A container
whose postStart fails is stopped, as one that failed is.
"""

from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.container.cri import driver as cri_driver
from zun.tests import base
from zun.tests.unit.container.cri import test_lifecycle_record

HOOK = {'exec': {'command': ['register']}}


def _member(hooks, sidecar=False):
    member = mock.Mock(
        uuid='m-web', container_id='id-web', status=consts.RUNNING,
        given_name='web',
        restart_policy={'Name': 'always'} if sidecar else {},
        healthcheck={'k8s_hooks': hooks} if hooks else {})
    member.name = 'capsule-c-web-1'
    return member


class TestAfterItHasStarted(base.TestCase):

    def setUp(self):
        super(TestAfterItHasStarted, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.driver._abandoned = set()
        self.driver._stopping = {}
        self.context = mock.Mock()
        self.capsule = mock.Mock(uuid='c-1', grace_period=None,
                                 restart_policy={'Name': 'no'})
        self.ran = []
        self.result = (0, b'', b'')

        def run(container_id, cmd, timeout):
            self.ran.append(cmd)
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
        for name, effect in (('_exec_in_container', run),
                             ('_save_record', None)):
            patcher = mock.patch.object(cri_driver.CriDriver, name,
                                        side_effect=effect)
            setattr(self, 'mock' + name, patcher.start())
            self.addCleanup(patcher.stop)

    def _stops(self):
        return [call[0][0].timeout for call in
                self.driver.runtime_stub.StopContainer.call_args_list]

    def test_it_is_run_and_the_container_goes_on(self):
        self.driver._after_it_started(self.context, self.capsule,
                                      _member({'postStart': HOOK}))

        self.assertEqual([['register']], self.ran)
        self.assertEqual([], self._stops())

    def test_one_that_fails_stops_the_container_and_fails_the_capsule(self):
        """Of a capsule that does not restart: there is no other try."""
        self.result = (1, b'secret', b'')
        member = _member({'postStart': HOOK})

        error = self.assertRaises(
            exception.PostStartHookFailed, self.driver._after_it_started,
            self.context, self.capsule, member)

        # kubezun reads this sentence: keep it.
        self.assertEqual('PostStart hook of container web failed: exited',
                         str(error))
        self.assertEqual([10], self._stops())
        record = member.healthcheck['k8s_lifecycle']
        self.assertEqual(1, record['post_start_failures'])
        self.assertEqual('exited', record['post_start_failure'])
        self.assertNotIn('secret', str(record))

    def test_how_the_container_ended_is_put_on_record_first(self):
        """It ran: who reads the capsule is to see that, and its exit."""
        self.result = (1, b'', b'')
        member = _member({'postStart': HOOK})
        with mock.patch.object(cri_driver.CriDriver, '_record_start') as (
                start), mock.patch.object(cri_driver.CriDriver,
                                          '_record_exit') as ended:
            self.assertRaises(
                exception.PostStartHookFailed,
                self.driver._after_it_started, self.context, self.capsule,
                member)

        start.assert_called_once_with(member)
        ended.assert_called_once_with(member)
        self.assertEqual(consts.STOPPED, member.status)
        member.save.assert_called_once_with(self.context)

    def test_its_pre_stop_is_run_before_it_is_stopped(self):
        self.result = (1, b'', b'')
        member = _member({'postStart': HOOK,
                          'preStop': {'exec': {'command': ['drain']}}})

        self.assertRaises(
            exception.PostStartHookFailed, self.driver._after_it_started,
            self.context, self.capsule, member)

        self.assertEqual([['register'], ['drain']], self.ran)

    def test_under_a_policy_that_restarts_the_capsule_goes_on(self):
        """The container is stopped; it is restarted as one that ended."""
        self.result = (1, b'', b'')
        self.capsule.restart_policy = {'Name': 'always'}

        self.driver._after_it_started(self.context, self.capsule,
                                      _member({'postStart': HOOK}))

        self.assertEqual([10], self._stops())

    def test_a_sidecar_is_always_one_that_restarts(self):
        self.result = (1, b'', b'')

        self.driver._after_it_started(
            self.context, self.capsule,
            _member({'postStart': HOOK}, sidecar=True))

        self.assertEqual([10], self._stops())

    def test_a_delete_does_not_wait_for_it(self):
        member = _member({'postStart': {'sleep': {'seconds': 3600}}})
        self.driver._abandoned.add('c-1')

        self.assertRaises(
            exception.CapsuleCreateAbandoned, self.driver._after_it_started,
            self.context, self.capsule, member)

    def test_the_failure_is_the_named_containers(self):
        self.result = (1, b'', b'')
        member = _member({'postStart': HOOK})
        try:
            with cri_driver._failing_names(member):
                self.driver._after_it_started(self.context, self.capsule,
                                              member)
        except exception.PostStartHookFailed as e:
            self.assertEqual('web', cri_driver.reasons.failed_container_of(e))
        else:
            self.fail('not raised')


class TestItIsRunAsSoonAsTheContainerIsStarted(
        test_lifecycle_record.LifecycleRecordTest):
    """Made as that test makes a member; its own tests come along."""

    def test_a_member_with_one_has_it_run_once_started(self):
        self.member.healthcheck = {'k8s_hooks': {'postStart': HOOK}}
        with mock.patch.object(cri_driver.CriDriver,
                               '_after_it_started') as after:
            self._create()

        after.assert_called_once_with(self.context, self.capsule,
                                      self.member)
        self.driver.runtime_stub.StartContainer.assert_called_once()

    def test_a_member_without_one_has_nothing_run(self):
        with mock.patch.object(cri_driver.CriDriver,
                               '_after_it_started') as after:
            self._create()

        after.assert_not_called()

    def test_a_container_of_its_own_has_none(self):
        """A hook is a capsule member's: the Container API takes none."""
        self.capsule.healthcheck = {'k8s_hooks': {'postStart': HOOK}}
        self.capsule.image = 'nginx:1'
        with mock.patch.object(cri_driver.CriDriver,
                               '_after_it_started') as after:
            self.driver._create_container(self.context, self.capsule,
                                          self.capsule, {})

        after.assert_not_called()
