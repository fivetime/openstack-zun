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

import contextlib
from unittest import mock

from zun.cni import api as cni_api
from zun.cni.binding import base as b_base
from zun.cni.plugins import zun_cni_registry
from zun.common import consts
from zun.common import exception
from zun.tests import base

UUID = 'c0ffee00-0000-4000-8000-000000000001'


# Seconds. A container waits this long for nothing, on average half of it.
LOOK_AGAIN = 0.125


class FakeVIF(object):
    def __init__(self, active=False, id='port-1'):
        self.active = active
        self.id = id


class FakeClock(object):
    """time.monotonic and time.sleep, with a hook on each sleep."""

    def __init__(self):
        self.now = 1000.0
        self.on_sleep = None

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.on_sleep:
            self.on_sleep()


class RegistryTest(base.TestCase):

    def setUp(self):
        super(RegistryTest, self).setUp()
        self.registry = {}
        with mock.patch.object(zun_cni_registry.neutron, 'NeutronAPI'):
            self.plugin = zun_cni_registry.ZunCNIRegistryPlugin(
                self.registry)
        self.clock = FakeClock()
        for name in ('monotonic', 'sleep'):
            p = mock.patch.object(zun_cni_registry.time, name,
                                  getattr(self.clock, name))
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(zun_cni_registry.lockutils, 'lock',
                              lambda *a, **k: contextlib.nullcontext())
        p.start()
        self.addCleanup(p.stop)
        self.work = []

        def do_work(params, fn):
            self.work.append(fn)
            if fn is b_base.connect:
                return {consts.DEFAULT_IFNAME: FakeVIF()}
        p = mock.patch.object(self.plugin, '_do_work', do_work)
        p.start()
        self.addCleanup(p.stop)

    def _params(self, containerid='sandbox-1'):
        params = mock.Mock()
        params.CNI_CONTAINERID = containerid
        params.args.K8S_POD_NAME = UUID
        return params

    def _set_active(self):
        entry = dict(self.registry[UUID])
        entry['vifs'] = {k: dict(v, active=True)
                         for k, v in entry['vifs'].items()}
        self.registry[UUID] = entry

    def test_an_add_ends_as_its_interfaces_are_active(self):
        self.clock.on_sleep = self._set_active
        vif = self.plugin.add(self._params())
        self.assertIsInstance(vif, FakeVIF)
        self.assertEqual(LOOK_AGAIN, self.clock.now - 1000.0)

    def test_an_add_waits_no_longer_than_it_is_waited_for(self):
        self.config(vif_active_timeout=60, group='cni_daemon')
        self.assertRaises(exception.ResourceNotReady,
                          self.plugin.add, self._params())
        # The plugin gave it up at DAEMON_TIMEOUT; not a minute.
        self.assertLess(self.clock.now - 1000.0, cni_api.DAEMON_TIMEOUT)

    def test_a_shorter_timeout_still_holds(self):
        self.config(vif_active_timeout=5, group='cni_daemon')
        self.assertRaises(exception.ResourceNotReady,
                          self.plugin.add, self._params())
        self.assertEqual(5, self.clock.now - 1000.0)

    def test_an_add_whose_sandbox_goes_away_ends_at_once(self):
        def gone():
            self.registry.pop(UUID, None)
        self.clock.on_sleep = gone
        self.assertRaises(exception.ResourceNotReady,
                          self.plugin.add, self._params())
        self.assertEqual(LOOK_AGAIN, self.clock.now - 1000.0)

    def test_an_add_whose_sandbox_is_taken_down_ends_at_once(self):
        def deleted():
            self.plugin.delete(self._params())
        self.clock.on_sleep = deleted
        self.assertRaises(exception.ResourceNotReady,
                          self.plugin.add, self._params())
        self.assertEqual(LOOK_AGAIN, self.clock.now - 1000.0)

    def test_an_add_replaced_by_another_sandbox_ends_at_once(self):
        def replaced():
            entry = dict(self.registry[UUID], containerid='sandbox-2')
            self.registry[UUID] = entry
        self.clock.on_sleep = replaced
        self.assertRaises(exception.ResourceNotReady,
                          self.plugin.add, self._params())
        self.assertEqual(LOOK_AGAIN, self.clock.now - 1000.0)

    def test_a_del_that_came_first_stops_its_add(self):
        # The runtime gave the ADD up and took the sandbox down; the ADD
        # gets to the registry after.
        self.plugin.delete(self._params())
        self.assertTrue(self.registry[UUID]['vif_unplugged'])
        self.assertRaises(exception.ResourceNotReady,
                          self.plugin.add, self._params())
        self.assertEqual(0, self.clock.now - 1000.0)
        # The next sandbox of the same capsule is not held back by it.
        self.clock.on_sleep = self._set_active
        self.plugin.add(self._params('sandbox-2'))
        self.assertEqual('sandbox-2', self.registry[UUID]['containerid'])

    def test_a_second_sandbox_given_up_is_stopped_as_well(self):
        # Sandbox 1 given up: its DEL first, its mark left.
        self.plugin.delete(self._params('sandbox-1'))
        # Sandbox 2 given up the same way: its DEL is not to be taken for
        # an old one, and its ADD is to stop.
        self.work.clear()
        self.plugin.delete(self._params('sandbox-2'))
        self.assertEqual([b_base.disconnect], self.work)
        self.assertEqual('sandbox-2', self.registry[UUID]['containerid'])
        self.assertTrue(self.registry[UUID]['vif_unplugged'])
        self.assertRaises(exception.ResourceNotReady,
                          self.plugin.add, self._params('sandbox-2'))
        self.assertEqual(0, self.clock.now - 1000.0)

    def test_an_old_del_still_leaves_a_sandbox_in_use_alone(self):
        self.clock.on_sleep = self._set_active
        self.plugin.add(self._params('sandbox-2'))
        self.work.clear()
        self.plugin.delete(self._params('sandbox-1'))
        self.assertEqual([], self.work)
        self.assertEqual('sandbox-2', self.registry[UUID]['containerid'])
        self.assertFalse(self.registry[UUID]['vif_unplugged'])
