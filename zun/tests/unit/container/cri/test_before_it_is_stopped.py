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

"""What a container asked to be done before it is stopped is done.

The preStop of a pod: a command in the container, or a wait, that ends
before the container is asked to stop, and whose time is part of what the
container is given. It is what takes a server out of its load balancer
before its listeners close.
"""

import threading
from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.container.cri import driver as cri_driver
from zun.tests import base


def _member(name, hook=None, sidecar=False):
    member = mock.Mock(
        uuid='m-' + name, container_id='id-' + name, status=consts.RUNNING,
        restart_policy={'Name': 'always'} if sidecar else {},
        healthcheck={'k8s_hooks': {'preStop': hook}} if hook else {})
    member.name = name
    return member


EXEC = {'exec': {'command': ['drain']}}


class _Base(base.TestCase):

    def setUp(self):
        super(_Base, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.driver._stopping = {}
        self.context = mock.Mock()
        self.now = [1000.0]
        patcher = mock.patch.object(cri_driver.time, 'monotonic',
                                    lambda: self.now[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.events = []
        self.lock = threading.Lock()
        self.hook_takes = 0
        self.hook_result = (0, b'', b'')

        def run(container_id, cmd, timeout):
            with self.lock:
                self.events.append(('hook', container_id, timeout))
                self.now[0] += self.hook_takes
            if isinstance(self.hook_result, Exception):
                raise self.hook_result
            return self.hook_result
        patcher = mock.patch.object(cri_driver.CriDriver,
                                    '_exec_in_container', side_effect=run)
        patcher.start()
        self.addCleanup(patcher.stop)

        def stop(request):
            with self.lock:
                self.events.append(('stop', request.container_id,
                                    request.timeout))
        self.driver.runtime_stub.StopContainer.side_effect = stop
        patcher = mock.patch.object(cri_driver.CriDriver, '_save_record')
        self.saved = patcher.start()
        self.addCleanup(patcher.stop)

    def _capsule(self, containers, init=()):
        return mock.Mock(uuid='c-1', container_id='sb-1',
                         containers=list(containers),
                         init_containers=list(init))


class TestBeforeACapsuleIsStopped(_Base):

    def test_it_runs_first_and_its_time_is_part_of_what_is_given(self):
        web = _member('web', EXEC)
        self.hook_takes = 8

        self.driver._stop_within(self._capsule([web]), 20, self.context)

        self.assertEqual([('hook', 'id-web', 20), ('stop', 'id-web', 12)],
                         self.events)

    def test_one_that_takes_all_the_time_leaves_two_seconds(self):
        web = _member('web', EXEC)
        self.hook_takes = 20

        self.driver._stop_within(self._capsule([web]), 20, self.context)

        self.assertEqual(('stop', 'id-web', 2), self.events[-1])

    def test_a_wait_is_waited_out_but_not_past_the_time(self):
        web = _member('web', {'sleep': {'seconds': 30}})

        def sleep(seconds):
            self.now[0] += seconds
        with mock.patch.object(cri_driver.time, 'sleep', sleep):
            self.driver._stop_within(self._capsule([web]), 20, self.context)

        self.assertEqual([('stop', 'id-web', 2)], self.events)
        self.assertEqual(1020.0, self.now[0])

    def test_with_no_time_at_all_it_is_not_run(self):
        web = _member('web', EXEC)

        self.driver._stop_within(self._capsule([web]), 0, self.context)

        self.assertEqual([('stop', 'id-web', 2)], self.events)

    def test_one_without_any_is_stopped_as_before(self):
        web = _member('web')

        self.driver._stop_within(self._capsule([web]), 20, self.context)

        self.assertEqual([('stop', 'id-web', 20)], self.events)

    def test_a_sidecar_begins_its_own_with_the_others_and_stops_last(self):
        """As kubelet: its preStop does not wait for the others to end."""
        web = _member('web', EXEC)
        mesh = _member('mesh', {'exec': {'command': ['leave']}},
                       sidecar=True)

        self.driver._stop_within(self._capsule([web], init=[mesh]), 20,
                                 self.context)

        order = [(what, who) for what, who, _time in self.events]
        self.assertEqual(('stop', 'id-mesh'), order[-1])
        self.assertLess(order.index(('hook', 'id-mesh')),
                        order.index(('stop', 'id-web')))
        self.assertEqual(1, order.count(('hook', 'id-mesh')))


class TestOneThatFailsDoesNotKeepTheContainer(_Base):
    """Counted, with the time and in a word why; its output is kept out."""

    def _stop(self):
        self.web = _member('web', EXEC)
        self.driver._stop_within(self._capsule([self.web]), 20, self.context)
        return (self.web.healthcheck.get('k8s_lifecycle') or {})

    def test_one_that_exits_with_an_error(self):
        self.hook_result = (3, b'the password is hunter2', b'')

        record = self._stop()

        self.assertEqual(('stop', 'id-web', 20), self.events[-1])
        self.assertEqual(1, record['pre_stop_failures'])
        self.assertEqual('exited', record['pre_stop_failure'])
        self.assertIsNotNone(record['pre_stop_failed_at'])
        self.assertNotIn('hunter2', str(record))
        self.saved.assert_called_once_with(self.context, self.web,
                                           'k8s_lifecycle')

    def test_one_that_does_not_end_in_time(self):
        self.hook_result = exception.Invalid('Command did not finish')

        self.assertEqual('timeout', self._stop()['pre_stop_failure'])

    def test_one_that_cannot_be_run(self):
        self.hook_result = RuntimeError('no such file')

        self.assertEqual('could-not-run', self._stop()['pre_stop_failure'])

    def test_one_that_succeeds_is_not_counted(self):
        self.assertNotIn('pre_stop_failures', self._stop())
        self.saved.assert_not_called()

    def test_the_count_only_grows_and_outlives_a_new_run(self):
        self.hook_result = (1, b'', b'')
        web = _member('web', EXEC)
        web.healthcheck['k8s_lifecycle'] = {'pre_stop_failures': 2,
                                            'pre_stop_failed_at': 5.0,
                                            'started_at': 1.0}

        self.driver._stop_within(self._capsule([web]), 20, self.context)
        self.assertEqual(3, web.healthcheck['k8s_lifecycle'][
            'pre_stop_failures'])

        cri_driver._note_lifecycle(web, restart=True)
        record = web.healthcheck['k8s_lifecycle']
        self.assertEqual(3, record['pre_stop_failures'])
        self.assertNotIn('started_at', record)


class TestBeforeOneIsStoppedForItsProbe(_Base):

    def test_it_runs_first_and_takes_from_the_time(self):
        web = _member('web', EXEC)
        self.hook_takes = 3

        left = self.driver._before_it_is_stopped(self.context, web, 7)

        self.assertEqual([('hook', 'id-web', 7)], self.events)
        self.assertEqual(4, left)

    def test_one_without_any_has_all_of_the_time(self):
        self.assertEqual(
            7, self.driver._before_it_is_stopped(self.context,
                                                 _member('web'), 7))
        self.assertEqual([], self.events)

    def test_stopped_for_its_probe_it_is_run(self):
        web = _member('web', EXEC)
        with mock.patch.object(cri_driver.CriDriver,
                               '_before_it_is_stopped',
                               return_value=4) as before:
            try:
                self.driver._stop_for_probe(self.context, web, 'liveness',
                                            True, grace=7)
            except Exception:
                # What it writes down afterwards is not this test's.
                pass

        before.assert_called_once_with(self.context, web, 7)
        self.assertEqual(('stop', 'id-web', 4), self.events[0])


class TestTheHelperIsThereForAHookToo(base.TestCase):
    """A caller rewrites an httpGet into the helper, as it does a probe's."""

    def test_a_container_with_only_a_hook_has_the_helper(self):
        driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        cri_driver.CONF.set_override('probe_helper_path', '/opt/probe')
        container = mock.Mock(healthcheck={'k8s_hooks': {'preStop': EXEC}})
        with mock.patch.object(cri_driver.os, 'listdir',
                               return_value=['probe']):
            self.assertIsNotNone(driver._probe_helper_mount(container))
            container.healthcheck = {}
            self.assertIsNone(driver._probe_helper_mount(container))
