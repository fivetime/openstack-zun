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

"""A capsule that is deleted is given the time it asked for to stop.

A sandbox is stopped with no time at all for what runs in it: the runtime
kills each container at once. Measured: a container that traps TERM and
says so, in a pod with a grace period of 20 seconds, said nothing when the
pod was deleted. A database is then stopped as by a power cut, every time.
"""

import threading
from unittest import mock

from zun.common import consts
from zun.container.cri import driver as cri_driver
from zun.tests import base


def _member(name, sidecar=False):
    member = mock.Mock(
        uuid='m-' + name, container_id='id-' + name, status=consts.RUNNING,
        restart_policy={'Name': 'always'} if sidecar else {},
        healthcheck={})
    member.name = name
    return member


class _Clock(object):
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class TestStoppedInItsOwnTime(base.TestCase):

    def setUp(self):
        super(TestStoppedInItsOwnTime, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.driver._stopping = {}
        self.context = mock.Mock()
        self.web = _member('web')
        self.db = _member('db')
        self.capsule = mock.Mock(
            uuid='c-1', container_id='sb-1', addresses=None,
            containers=[self.web, self.db], init_containers=[])
        self.calls = []
        self.lock = threading.Lock()
        self.clock = _Clock()
        patcher = mock.patch.object(cri_driver.time, 'monotonic', self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.takes = {}

        def stop(request):
            with self.lock:
                self.calls.append((request.container_id, request.timeout))
                self.clock.now += self.takes.get(request.container_id, 0)
        self.driver.runtime_stub.StopContainer.side_effect = stop
        for name in ('_delete_sandbox', '_delete_neutron_ports',
                     '_release_shares', '_remove_files_of'):
            patcher = mock.patch.object(cri_driver.CriDriver, name)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(cri_driver.CriDriver, 'is_released',
                                    return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _delete(self, force=False, **kw):
        self.driver.delete_capsule(self.context, self.capsule, force, **kw)

    def test_with_no_time_asked_for_it_is_stopped_as_before(self):
        self._delete()

        self.assertEqual([], self.calls)
        self._delete_sandbox.assert_called_once()

    def test_each_container_has_the_whole_of_the_time(self):
        """At once, and not one after the other with what the last left."""
        self.takes['id-web'] = 15

        self._delete(grace=20)

        self.assertEqual({('id-web', 20), ('id-db', 20)}, set(self.calls))
        self._delete_sandbox.assert_called_once()

    def test_the_sandbox_is_stopped_after_them(self):
        order = []
        self.driver.runtime_stub.StopContainer.side_effect = (
            lambda request: order.append('container'))
        self._delete_sandbox.side_effect = (
            lambda *a, **k: order.append('sandbox'))

        self._delete(grace=20)

        self.assertEqual(['container', 'container', 'sandbox'], order)

    def test_a_sidecar_goes_after_what_it_serves_with_what_is_left(self):
        mesh = _member('mesh', sidecar=True)
        self.capsule.init_containers = [mesh]
        self.capsule.containers = [self.web]
        self.takes['id-web'] = 12

        self._delete(grace=20)

        self.assertEqual([('id-web', 20), ('id-mesh', 8)], self.calls)

    def test_the_last_is_left_two_seconds_at_least(self):
        mesh = _member('mesh', sidecar=True)
        self.capsule.init_containers = [mesh]
        self.capsule.containers = [self.web]
        self.takes['id-web'] = 20

        self._delete(grace=20)

        self.assertEqual([('id-web', 20), ('id-mesh', 2)], self.calls)

    def test_no_time_at_all_is_still_asked_to_stop(self):
        """Killed at once is what a forced delete is for."""
        self._delete(grace=0)

        self.assertEqual({('id-web', 2), ('id-db', 2)}, set(self.calls))

    def test_forced_it_is_given_none(self):
        self._delete(force=True, grace=20)

        self.assertEqual([], self.calls)

    def test_what_does_not_run_is_not_stopped(self):
        self.db.status = consts.STOPPED
        self.web.container_id = None

        self._delete(grace=20)

        self.assertEqual([], self.calls)

    def test_one_that_will_not_stop_does_not_keep_the_sandbox(self):
        self.driver.runtime_stub.StopContainer.side_effect = RuntimeError(
            'gone')

        self._delete(grace=20)

        self._delete_sandbox.assert_called_once()

    def test_nothing_is_remembered_of_it_afterwards(self):
        self._delete(grace=20)

        self.assertEqual({}, self.driver._stopping)


class TestOneStillBeingMadeIsStoppedInItsTimeToo(base.TestCase):
    """A delete gives up the create, which then unmakes what it made.

    An init container may be running in it, a migration as likely as not.
    A kubelet stops every container of a pod that runs, that one too.
    """

    def setUp(self):
        super(TestOneStillBeingMadeIsStoppedInItsTimeToo, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.driver._stopping = {}
        self.driver._asked = {}
        self.driver._abandoned = set()
        self.context = mock.Mock()
        self.migrate = _member('migrate')
        self.web = _member('web')
        self.web.status = consts.CREATING
        self.web.container_id = None
        self.capsule = mock.Mock(
            uuid='c-1', container_id='sb-1', addresses=None,
            containers=[self.web], init_containers=[self.migrate])
        self.calls = []
        self.driver.runtime_stub.StopContainer.side_effect = (
            lambda request: self.calls.append((request.container_id,
                                               request.timeout)))
        patcher = mock.patch.object(cri_driver.time, 'monotonic',
                                    lambda: 1000.0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_an_init_container_that_runs_is_asked_to_stop(self):
        self.driver._stop_within(self.capsule, 20)

        self.assertEqual([('id-migrate', 20)], self.calls)

    def test_one_that_has_ended_is_not(self):
        self.migrate.status = consts.STOPPED

        self.driver._stop_within(self.capsule, 20)

        self.assertEqual([], self.calls)

    def test_the_create_given_up_stops_what_runs_in_the_time_asked(self):
        self.driver.hurry_stop('c-1', 20)

        self.driver._stop_what_runs_of_abandoned(self.context, self.capsule)

        self.assertEqual([('id-migrate', 20)], self.calls)

    def test_given_up_with_no_time_asked_it_stops_nothing_first(self):
        self.driver._stop_what_runs_of_abandoned(self.context, self.capsule)

        self.assertEqual([], self.calls)

    def test_the_time_asked_is_forgotten_with_the_delete(self):
        self.driver.hurry_stop('c-1', 20)
        self.driver.forget_abandoned('c-1')

        self.assertEqual({}, self.driver._asked)

    def test_asked_twice_the_shorter_time_holds(self):
        self.driver.hurry_stop('c-1', 5)
        self.driver.hurry_stop('c-1', 20)

        self.driver._stop_what_runs_of_abandoned(self.context, self.capsule)

        self.assertEqual([('id-migrate', 5)], self.calls)


class TestAskedAgainWithLessTimeItIsStoppedSooner(base.TestCase):
    """kubectl delete --grace-period=N on a pod that is already going."""

    def setUp(self):
        super(TestAskedAgainWithLessTimeItIsStoppedSooner, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.driver._asked = {}
        self.driver._stopping = {}
        self.web = _member('web')
        self.capsule = mock.Mock(uuid='c-1', container_id='sb-1',
                                 containers=[self.web], init_containers=[])
        self.calls = []
        self.first_is_in = threading.Event()
        self.let_go = threading.Event()

        def stop(request):
            self.calls.append(request.timeout)
            if len(self.calls) == 1:
                self.first_is_in.set()
                self.let_go.wait(10)
            else:
                self.let_go.set()
        self.driver.runtime_stub.StopContainer.side_effect = stop

    def _stop_in_background(self, grace):
        thread = threading.Thread(
            target=self.driver._stop_within, args=(self.capsule, grace))
        thread.start()
        self.addCleanup(thread.join, 10)
        self.assertTrue(self.first_is_in.wait(10))
        return thread

    def test_those_still_running_are_asked_again_with_the_less(self):
        thread = self._stop_in_background(300)

        self.driver.hurry_stop('c-1', 5)
        thread.join(10)

        self.assertFalse(thread.is_alive())
        self.assertEqual(300, self.calls[0])
        self.assertEqual(1, len(self.calls[1:]))
        self.assertLessEqual(self.calls[1], 5)
        self.assertGreaterEqual(self.calls[1], 2)

    def test_more_time_is_not_given(self):
        thread = self._stop_in_background(30)

        self.driver.hurry_stop('c-1', 300)
        self.assertEqual([30], self.calls)
        self.let_go.set()
        thread.join(10)

    def test_one_that_is_not_being_stopped_is_left_alone(self):
        self.driver.hurry_stop('c-other', 5)

        self.assertEqual([], self.calls)


class TestStoppedForItsProbeItHasItsTimeToo(base.TestCase):
    """A container whose probe failed is stopped as kubelet stops it.

    In the time the probe itself names, or else the capsule's; ten
    seconds, as it was, for one that names neither.
    """

    def setUp(self):
        super(TestStoppedForItsProbeItHasItsTimeToo, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.capsule = mock.Mock(uuid='c-1', grace_period=None)
        self.web = _member('web')
        self.web.healthcheck = {'k8s_probes': {'livenessProbe': {}}}

    def _time(self, kind='liveness'):
        return self.driver._time_to_stop_for_probe(self.capsule, self.web,
                                                   kind)

    def test_ten_seconds_as_before_when_nothing_says(self):
        self.assertEqual(10, self._time())
        self.web.healthcheck = None
        self.assertEqual(10, self._time())

    def test_the_time_of_its_capsule(self):
        self.capsule.grace_period = 45

        self.assertEqual(45, self._time())

    def test_the_time_its_probe_names_goes_before(self):
        self.capsule.grace_period = 45
        self.web.healthcheck['k8s_probes']['livenessProbe'] = {
            'terminationGracePeriodSeconds': 7}

        self.assertEqual(7, self._time())
        # Another probe's is not this one's.
        self.assertEqual(45, self._time('startup'))

    def test_two_seconds_at_the_least_and_no_more_than_the_node_allows(self):
        self.capsule.grace_period = 0
        self.assertEqual(2, self._time())

        cri_driver.CONF.set_override('capsule_grace_period_max', 60,
                                     group='compute')
        self.capsule.grace_period = 7200
        self.assertEqual(60, self._time())

    def test_it_is_stopped_in_that_time(self):
        self.web.healthcheck['k8s_probes']['livenessProbe'] = {
            'terminationGracePeriodSeconds': 7}
        self.driver._save_record = mock.Mock()
        with mock.patch.object(cri_driver.CriDriver, '_stopped_for_probe',
                               create=True), \
                mock.patch.object(cri_driver, '_note_stop_for_probe',
                                  create=True):
            try:
                self.driver._stop_for_probe({}, self.web, 'liveness', True,
                                            grace=7)
            except Exception:
                # What it writes down afterwards is not this test's.
                pass

        request = self.driver.runtime_stub.StopContainer.call_args.args[0]
        self.assertEqual(7, request.timeout)
