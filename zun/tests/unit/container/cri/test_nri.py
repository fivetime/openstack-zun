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

import fcntl
import json
import os
import tempfile
from unittest import mock

from zun.common import exception
import zun.conf
from zun.container.cri import driver as cri_driver
from zun.container.cri import nri
from zun.tests import base

CONF = zun.conf.CONF

ALL = ['init', 'pids-limit', 'shm-size', 'tmpfs', 'ulimits']


def _container(**fields):
    defaults = dict(extra_hosts=None, ulimits=None, shm_size=None,
                    read_only=None, init=None, group_add=None,
                    oom_score_adj=None, tmpfs=None, dns_options=None,
                    user=None, privileged=False, healthcheck=None,
                    pids_limit=None, memory=None, runtime=None,
                    environment=None, disk=None)
    defaults.update(fields)
    return mock.Mock(**defaults)


class _StateFile(base.TestCase):
    """A state file as the plugin leaves it, held or let go of."""

    def setUp(self):
        super(_StateFile, self).setUp()
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, 'state')
        CONF.set_override('cri_nri_state_file', self.path)
        self.held = None
        self.addCleanup(self._let_go)

    def _hold(self, features=ALL):
        with open(self.path, 'w') as f:
            json.dump({'version': 't', 'features': features}, f)
        self.held = open(self.path)
        fcntl.flock(self.held, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _let_go(self):
        if self.held is not None:
            self.held.close()
            self.held = None


class TestOffered(_StateFile):

    def test_no_state_file_offers_nothing(self):
        self.assertEqual(frozenset(), nri.offered())

    def test_what_a_running_plugin_offers(self):
        self._hold(['pids-limit', 'tmpfs'])
        self.assertEqual({'pids-limit', 'tmpfs'}, nri.offered())

    def test_a_file_left_by_a_plugin_that_died_offers_nothing(self):
        self._hold()
        self._let_go()
        self.assertEqual(frozenset(), nri.offered())

    def test_a_file_that_cannot_be_read_offers_nothing(self):
        with open(self.path, 'w') as f:
            f.write('not json')
        self.held = open(self.path)
        fcntl.flock(self.held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(frozenset(), nri.offered())

    def test_asking_does_not_take_the_lock_from_the_plugin(self):
        self._hold()
        nri.offered()
        nri.offered()
        self.assertEqual(set(ALL), nri.offered())


class TestAnnotations(base.TestCase):

    def test_nothing_asked_for_is_no_annotation(self):
        self.assertEqual({}, nri.annotations(_container(init=False)))

    def test_each_option_is_written_as_the_plugin_reads_it(self):
        written = nri.annotations(_container(
            init=True, pids_limit=40, shm_size=128,
            tmpfs={'/run': 'size=64m'},
            ulimits=[{'name': 'nofile', 'soft': 1024, 'hard': 2048}]))

        self.assertEqual('true', written['zun.openstack.org/nri.init'])
        self.assertEqual('40', written['zun.openstack.org/nri.pids-limit'])
        self.assertEqual(str(128 * 1024 * 1024),
                         written['zun.openstack.org/nri.shm-size'])
        self.assertEqual({'/run': 'size=64m'}, json.loads(
            written['zun.openstack.org/nri.tmpfs']))
        self.assertEqual(
            [{'name': 'nofile', 'soft': 1024, 'hard': 2048}],
            json.loads(written['zun.openstack.org/nri.ulimits']))
        self.assertEqual(5, len(written))

    def test_what_was_asked_for_by_feature(self):
        self.assertEqual(
            ['pids-limit', 'tmpfs'],
            nri.features(_container(pids_limit=4, tmpfs={'/t': ''})))


class TestMissing(_StateFile):

    def test_without_the_plugin_everything_asked_for_is_missing(self):
        missing = nri.missing(_container(pids_limit=4, shm_size=64), 'runc')

        self.assertEqual([('pids_limit', '--pids-limit'),
                          ('shm_size', '--shm-size')], missing)

    def test_with_the_plugin_nothing_is(self):
        self._hold()
        self.assertEqual([], nri.missing(_container(
            init=True, pids_limit=4, shm_size=64, tmpfs={'/t': ''},
            ulimits=[{'name': 'nproc', 'soft': 1, 'hard': 1}]), 'runc'))

    def test_what_the_plugin_does_not_offer_is_missing(self):
        self._hold(['pids-limit', 'shm-size', 'tmpfs', 'ulimits'])
        self.assertEqual([('init', '--init')],
                         nri.missing(_container(init=True, pids_limit=4),
                                     'runc'))

    def test_a_runtime_that_drops_a_limit_is_not_trusted_with_it(self):
        self._hold()
        CONF.set_override('runtimes_dropping_pids_limit', ['kata-qemu'])
        CONF.set_override('runtimes_dropping_shm_size', ['kata-qemu'])
        container = _container(pids_limit=4, shm_size=64, tmpfs={'/t': ''})

        self.assertEqual([('pids_limit', '--pids-limit'),
                          ('shm_size', '--shm-size')],
                         nri.missing(container, 'kata-qemu'))
        self.assertEqual([], nri.missing(container, 'runc'))


class TestDriver(_StateFile):

    def _driver(self):
        drv = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        drv._host_io_ok = True
        drv.runtime_stub = mock.Mock()
        return drv

    def test_the_options_pass_where_the_plugin_is(self):
        self._hold()
        cri_driver._refuse_what_cri_cannot_carry(_container(
            init=True, pids_limit=4, shm_size=64, memory='512',
            tmpfs={'/t': ''},
            ulimits=[{'name': 'nproc', 'soft': 1, 'hard': 1}]))

    def test_the_host_says_at_once_what_it_cannot_apply(self):
        asked = self._driver().unenforceable_limits(_container(
            init=True, shm_size=64, blkio_weight=None, device_read_bps=None,
            device_write_bps=None, device_read_iops=None,
            device_write_iops=None))

        self.assertEqual([('init', '--init'), ('shm_size', '--shm-size')],
                         asked)

    def test_shm_larger_than_the_memory_limit_is_refused(self):
        self._hold()
        error = self.assertRaises(
            exception.Invalid, cri_driver._refuse_what_cri_cannot_carry,
            _container(shm_size=1024, memory='512'))
        self.assertIn('shm_size', str(error))

    def test_shm_without_a_memory_limit_passes(self):
        self._hold()
        cri_driver._refuse_what_cri_cannot_carry(_container(shm_size=1024))

    def test_shm_size_is_refused_beside_a_volume_at_dev_shm(self):
        self._hold()
        volume = mock.Mock(container_path='/dev/shm')
        container = _container(shm_size=64, uuid='c-1')
        error = self.assertRaises(
            exception.Invalid, cri_driver._refuse_shm_over_a_volume,
            container, {'c-1': [volume]})
        self.assertIn('/dev/shm', str(error))
        cri_driver._refuse_shm_over_a_volume(
            _container(uuid='c-1'), {'c-1': [volume]})

    def _status(self, annotations):
        info = {'runtimeSpec': {'annotations': annotations}}
        return mock.Mock(info={'info': json.dumps(info)})

    def test_a_container_the_plugin_saw_is_kept(self):
        drv = self._driver()
        drv.runtime_stub.ContainerStatus.return_value = self._status(
            {nri.APPLIED: 'pids-limit,tmpfs'})

        drv._check_the_plugin_saw(
            _container(pids_limit=4, tmpfs={'/t': ''}), 'id-1')

        drv.runtime_stub.RemoveContainer.assert_not_called()

    def test_a_container_made_while_the_plugin_was_away_is_removed(self):
        drv = self._driver()
        drv.runtime_stub.ContainerStatus.return_value = self._status({})

        error = self.assertRaises(
            exception.ZunException, drv._check_the_plugin_saw,
            _container(pids_limit=4), 'id-1')

        self.assertIn('--pids-limit', str(error))
        removed = drv.runtime_stub.RemoveContainer.call_args[0][0]
        self.assertEqual('id-1', removed.container_id)

    def test_a_container_that_asked_for_nothing_is_not_looked_at(self):
        drv = self._driver()

        drv._check_the_plugin_saw(_container(), 'id-1')

        drv.runtime_stub.ContainerStatus.assert_not_called()
