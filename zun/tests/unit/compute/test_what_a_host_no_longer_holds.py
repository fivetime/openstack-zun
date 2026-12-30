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

"""A host that was away comes back to a runtime the records moved on from.

While it was down its containers were removed by their owners, or started
again on other hosts. Its runtime knows none of that: the sandboxes are
still there, and dockerd starts those with a restart policy by itself.
What the records do not put on this host is removed when the service
starts -- before it restores anything, before it takes a request -- and
only if the records are about this machine at all.
"""

import os
import tempfile
import time
from unittest import mock

from zun.common import rpc_service
from zun.compute import identity
from zun.compute import manager
import zun.conf
from zun.container.cri import driver as cri_driver
from zun.container.docker import driver as docker_driver
from zun.container import orphan
from zun.cmd import compute as compute_cmd
from zun.common import consts
from zun.common import exception
from zun.db import api as dbapi
from zun.tests import base
from zun.tests.unit.db import base as db_base
from zun.tests.unit.db import utils as db_utils

CONF = zun.conf.CONF
HERE = 'node-1'
MINE = '11111111-1111-1111-1111-111111111111'
GONE = '22222222-2222-2222-2222-222222222222'
MOVED = '33333333-3333-3333-3333-333333333333'
NOWHERE = '44444444-4444-4444-4444-444444444444'
ROWS = {MINE: HERE, MOVED: 'node-2', NOWHERE: None}


def _rows(context, uuids):
    return {u: ROWS[u] for u in uuids if u in ROWS}


class _NothingBeingMoved(base.TestCase):
    """Where the rows are stood in for, so is what is being moved."""

    def setUp(self):
        super().setUp()
        patch = mock.patch('zun.db.api.taken_from', return_value=set())
        self.taken = patch.start()
        self.addCleanup(patch.stop)


class TestWhatTheRecordsPutHere(_NothingBeingMoved):

    @mock.patch('zun.db.api.hosts_of_containers', side_effect=_rows)
    def test_one_being_moved_off_this_host_is_not_held_here(self, _db):
        # Its row names this host until another has it.
        self.taken.return_value = {MINE}
        self.assertEqual(set(), orphan.held_here(None, [MINE, GONE], HERE))
        self.taken.assert_called_once_with(None, HERE, {MINE})

    @mock.patch('zun.db.api.hosts_of_containers', side_effect=_rows)
    def test_only_a_row_naming_this_host_holds_it_here(self, _db):
        self.assertEqual(
            {MINE},
            orphan.held_here(None, [MINE, GONE, MOVED, NOWHERE], HERE))

    @mock.patch('zun.db.api.hosts_of_containers')
    def test_nothing_found_asks_nothing(self, db):
        self.assertEqual(set(), orphan.held_here(None, [], HERE))
        db.assert_not_called()

    def test_with_no_minimum_age_one_of_unknown_age_goes_too(self):
        removed = []
        result = orphan.sweep(
            'ns', [orphan.RuntimeObject('a', None)], lambda o: False,
            lambda o: removed.append(o.ident), 0)
        self.assertEqual((1, 0, 0), result)
        self.assertEqual(['a'], removed)

    def test_with_a_minimum_age_one_of_unknown_age_stays(self):
        removed = []
        result = orphan.sweep(
            'ns', [orphan.RuntimeObject('a', None)], lambda o: False,
            lambda o: removed.append(o.ident), 300)
        self.assertEqual((0, 1, 0), result)
        self.assertEqual([], removed)


class TestTheRowsAskedAfter(db_base.DbTestCase):

    def test_each_kind_of_row_and_none_that_was_not_asked_after(self):
        def row(uuid, host, kind):
            db_utils.create_test_container(
                context=self.context, uuid=uuid, name='n-' + uuid[:4],
                host=host, container_type=kind,
                project_id='another-project')
        row(MINE, HERE, consts.TYPE_CONTAINER)
        row(MOVED, 'node-2', consts.TYPE_CAPSULE)
        row(NOWHERE, None, consts.TYPE_CAPSULE_CONTAINER)
        row('55555555-5555-5555-5555-555555555555', HERE,
            consts.TYPE_CONTAINER)
        self.assertEqual(
            {MINE: HERE, MOVED: 'node-2', NOWHERE: None},
            dbapi._get_dbdriver_instance().hosts_of_containers(
                self.context, [MINE, GONE, MOVED, NOWHERE], chunk=2))


def _sandbox(ident, owner):
    item = mock.Mock()
    item.id = ident
    item.labels = {cri_driver.CriDriver.OWNER_LABEL: owner} if owner else {}
    item.created_at = int((time.time() - 5) * 1e9)
    return item


class TestSandboxesOfACriHost(_NothingBeingMoved):

    def setUp(self):
        super(TestSandboxesOfACriHost, self).setUp()
        CONF.set_override('host', HERE)
        self.drv = mock.Mock(spec=cri_driver.CriDriver)
        self.drv.runtime_stub = mock.Mock()
        self.drv.OWNER_LABEL = cri_driver.CriDriver.OWNER_LABEL
        self.drv.runtime_stub.ListPodSandbox.return_value.items = [
            _sandbox('s-mine', MINE), _sandbox('s-gone', GONE),
            _sandbox('s-moved', MOVED), _sandbox('s-nowhere', NOWHERE),
            _sandbox('s-kubelet', None)]

    def _removed(self):
        return sorted(
            call.args[0].pod_sandbox_id
            for call in self.drv.runtime_stub.RemovePodSandbox.call_args_list)

    @mock.patch('zun.db.api.hosts_of_containers', side_effect=_rows)
    def test_at_start_what_is_not_this_hosts_goes_whatever_its_age(
            self, db):
        result = cri_driver.CriDriver.reap_orphans(self.drv, None, 0)
        self.assertEqual(['s-gone', 's-moved', 's-nowhere'], self._removed())
        self.assertEqual((3, 0, 0), result)
        # Asked about what is here, not about everything there is.
        self.assertEqual({MINE, GONE, MOVED, NOWHERE},
                         set(db.call_args.args[1]))

    @mock.patch('zun.db.api.hosts_of_containers', side_effect=_rows)
    def test_a_running_host_leaves_the_young_alone(self, _db):
        result = cri_driver.CriDriver.reap_orphans(self.drv, None, 300)
        self.assertEqual([], self._removed())
        self.assertEqual((0, 3, 0), result)

    @mock.patch('zun.db.api.hosts_of_containers',
                side_effect=RuntimeError('no database'))
    def test_records_that_cannot_be_read_remove_nothing(self, _db):
        self.assertRaises(RuntimeError, cri_driver.CriDriver.reap_orphans,
                          self.drv, None, 0)
        self.assertEqual([], self._removed())


def _docker(ident, name):
    return {'Id': ident, 'Names': ['/' + name],
            'Created': int(time.time()) - 5}


class TestContainersOfADockerHost(_NothingBeingMoved):

    def setUp(self):
        super(TestContainersOfADockerHost, self).setUp()
        CONF.set_override('host', HERE)
        self.docker = mock.MagicMock()
        self.docker.list_containers.return_value = [
            _docker('d-mine', 'zun-' + MINE), _docker('d-gone', 'zun-' + GONE),
            _docker('d-moved', 'zun-' + MOVED),
            _docker('d-other', 'zun-registry'), _docker('d-plain', 'web')]
        client = mock.patch.object(docker_driver.docker_utils,
                                   'docker_client')
        client.start().return_value.__enter__.return_value = self.docker
        self.addCleanup(client.stop)
        self.drv = mock.Mock(spec=docker_driver.DockerDriver)
        self.drv._get_container_uuids = (
            lambda found: docker_driver.DockerDriver._get_container_uuids(
                self.drv, found))

    def _reap(self, min_age):
        return docker_driver.DockerDriver._reap_what_no_record_puts_here(
            self.drv, None, min_age, False)

    @mock.patch('zun.db.api.hosts_of_containers', side_effect=_rows)
    def test_one_dockerd_kept_that_no_record_puts_here_is_removed(self, _db):
        self.assertEqual((2, 0, 0), self._reap(0))
        self.assertEqual(
            [mock.call('d-gone', force=True),
             mock.call('d-moved', force=True)],
            self.docker.remove_container.call_args_list)

    @mock.patch('zun.db.api.hosts_of_containers', side_effect=_rows)
    def test_a_running_host_leaves_the_young_alone(self, _db):
        self.assertEqual((0, 2, 0), self._reap(300))
        self.docker.remove_container.assert_not_called()

    @mock.patch('zun.db.api.hosts_of_containers',
                side_effect=RuntimeError('no database'))
    def test_records_that_cannot_be_read_remove_nothing(self, _db):
        self.assertRaises(RuntimeError, self._reap, 0)
        self.docker.remove_container.assert_not_called()

    def test_both_halves_are_one_sweep_and_dockerd_is_given_time(self):
        self.drv._reap_what_dockerd_disowns.return_value = (1, 0, 0)
        self.drv._reap_what_no_record_puts_here.return_value = (2, 1, 0)
        self.assertEqual(
            (3, 1, 0),
            docker_driver.DockerDriver.reap_orphans(self.drv, 'ctx', 0))
        self.drv._reap_what_dockerd_disowns.assert_called_once_with(
            CONF.compute.reclaim_orphan_containers_min_age, False)
        self.drv._reap_what_no_record_puts_here.assert_called_once_with(
            'ctx', 0, False)


class TestWhichMachineThisIs(base.TestCase):

    def setUp(self):
        super(TestWhichMachineThisIs, self).setUp()
        self.path = os.path.join(tempfile.mkdtemp(), 'compute_id')
        CONF.set_override('identity_file', self.path, group='compute')
        node = mock.patch.object(identity.objects.ComputeNode, 'get_by_name')
        self.node = node.start()
        self.addCleanup(node.stop)
        self.node.return_value.uuid = MINE

    def _file(self):
        with open(self.path) as f:
            return f.read()

    def test_the_first_meeting_is_written_down(self):
        identity.check(None, HERE)
        self.assertEqual(MINE + '\n', self._file())
        self.assertEqual(0o644, os.stat(self.path).st_mode & 0o777)

    def test_the_same_machine_starts(self):
        identity.check(None, HERE)
        identity.check(None, HERE)

    def test_a_record_of_another_machine_stops_it(self):
        identity.check(None, HERE)
        self.node.return_value.uuid = GONE
        self.assertRaises(exception.HostIdentityMismatch,
                          identity.check, None, HERE)
        self.assertEqual(MINE + '\n', self._file())

    def test_records_that_do_not_know_the_name_stop_it(self):
        identity.check(None, HERE)
        self.node.side_effect = exception.ComputeNodeNotFound(
            compute_node=HERE)
        self.assertRaises(exception.HostIdentityMismatch,
                          identity.check, None, HERE)

    def test_a_file_that_says_nothing_stops_it(self):
        with open(self.path, 'w') as f:
            f.write('')
        self.assertRaises(exception.HostIdentityMismatch,
                          identity.check, None, HERE)

    def test_a_new_machine_with_no_record_yet_starts_and_is_kept_later(self):
        self.node.side_effect = exception.ComputeNodeNotFound(
            compute_node=HERE)
        identity.check(None, HERE)
        self.assertFalse(os.path.exists(self.path))
        self.assertFalse(identity.remember(None, HERE))
        self.node.side_effect = None
        self.assertTrue(identity.remember(None, HERE))
        self.assertEqual(MINE + '\n', self._file())

    def test_no_file_named_compares_nothing(self):
        CONF.set_override('identity_file', '', group='compute')
        self.assertTrue(identity.check(None, HERE))
        self.node.assert_not_called()

    def _manager(self, held):
        mgr = mock.Mock(spec=manager.Manager)
        mgr.host = HERE
        mgr.driver = mock.Mock()
        mgr.driver.owners_held.return_value = held
        mgr.capsule_driver = mock.Mock()
        mgr.capsule_driver.owners_held.return_value = []
        self.node.side_effect = exception.ComputeNodeNotFound(
            compute_node=HERE)
        return mgr

    def test_a_new_machine_holding_nothing_starts(self):
        manager.Manager.know_this_host(self._manager([]), None)

    def test_one_no_record_knows_that_holds_containers_does_not(self):
        # Under a new name, or shown another cloud's records, with no
        # file yet: everything it runs would be removed as no host's.
        mgr = self._manager([MINE, GONE])
        self.assertRaises(exception.HostHoldsWhatNoRecordKnows,
                          manager.Manager.know_this_host, mgr, None)
        self.assertFalse(os.path.exists(self.path))
        mgr.driver.reap_orphans.assert_not_called()

    def test_a_runtime_that_cannot_be_asked_does_not_start_it_either(self):
        mgr = self._manager([])
        mgr.capsule_driver.owners_held.side_effect = RuntimeError('away')
        self.assertRaises(RuntimeError,
                          manager.Manager.know_this_host, mgr, None)

    def test_a_known_machine_is_not_asked_what_it_holds(self):
        mgr = self._manager([MINE])
        self.node.side_effect = None
        manager.Manager.know_this_host(mgr, None)
        mgr.driver.owners_held.assert_not_called()

    def test_the_command_asks_the_records_alone(self):
        mgr = self._manager([MINE])
        manager.Manager.know_this_host(mgr, None, use_runtime=False)
        mgr.driver.owners_held.assert_not_called()


class TestTheOrderOfAStart(base.TestCase):

    def setUp(self):
        super().setUp()
        # What was moved from the host is read before a round, and said
        # after it: neither is what is looked at here.
        for name in ('moves_left_on', 'moves_cleaned', 'update_zun_service'):
            patcher = mock.patch.object(dbapi, name, return_value=[])
            patcher.start()
            self.addCleanup(patcher.stop)

    def _manager(self):
        mgr = mock.Mock(spec=manager.Manager)
        mgr.host = HERE
        mgr.driver = mock.Mock()
        mgr.driver.reap_orphans.return_value = (0, 0, 0)
        mgr.capsule_driver = mgr.driver
        return mgr

    def test_the_sweep_comes_before_anything_is_restored(self):
        mgr = self._manager()
        order = mock.Mock()
        mgr._reap_what_is_not_held_here = order.reap
        mgr._init_containers = order.restore
        manager.Manager.init_containers(mgr, 'ctx')
        self.assertEqual(
            [mock.call.reap('ctx', at_start=True), mock.call.restore('ctx')],
            order.mock_calls)

    def test_at_start_there_is_no_minimum_age(self):
        mgr = self._manager()
        manager.Manager._reap_what_is_not_held_here(mgr, 'ctx', at_start=True)
        mgr.driver.reap_orphans.assert_called_once_with(
            'ctx', 0, dry_run=False)

    def test_later_rounds_keep_it(self):
        mgr = self._manager()
        manager.Manager._reap_what_is_not_held_here(mgr, 'ctx')
        mgr.driver.reap_orphans.assert_called_once_with(
            'ctx', CONF.compute.reclaim_orphan_containers_min_age,
            dry_run=False)

    def test_a_sweep_that_fails_does_not_keep_the_host_down(self):
        mgr = self._manager()
        mgr.driver.reap_orphans.side_effect = RuntimeError('runtime away')
        manager.Manager._reap_what_is_not_held_here(mgr, 'ctx', at_start=True)

    def test_switched_off_it_is_off_at_start_too(self):
        CONF.set_override('reclaim_orphan_containers', 'off',
                          group='compute')
        mgr = self._manager()
        manager.Manager._reap_what_is_not_held_here(mgr, 'ctx', at_start=True)
        mgr.driver.reap_orphans.assert_not_called()

    @mock.patch.object(rpc_service, 'servicegroup')
    def test_a_machine_the_records_are_not_about_sends_no_heartbeat(
            self, group):
        endpoint = mock.Mock()
        endpoint.know_this_host.side_effect = exception.HostIdentityMismatch(
            host=HERE, path='p', kept='a', recorded='b')
        service = mock.Mock(spec=rpc_service.Service)
        service.endpoints = [endpoint]
        self.assertRaises(exception.HostIdentityMismatch,
                          rpc_service.Service.start, service)
        group.setup.assert_not_called()
        endpoint.init_containers.assert_not_called()


class TestTheCommandItself(base.TestCase):

    @mock.patch.object(compute_cmd.service, 'launch')
    @mock.patch.object(compute_cmd.rpc_service.Service, 'create')
    @mock.patch.object(compute_cmd.zun_service, 'prepare_service')
    @mock.patch.object(compute_cmd.priv_context, 'init')
    @mock.patch('zun.compute.manager.Manager')
    def test_it_ends_rather_than_try_again_for_ever(
            self, mgr, _priv, _prepare, create, launch):
        mgr.return_value.know_this_host.side_effect = (
            exception.HostIdentityMismatch(
                host=HERE, path='p', kept='a', recorded='b'))
        self.assertEqual(
            1, self.assertRaises(SystemExit, compute_cmd.main).code)
        create.assert_not_called()
        launch.assert_not_called()

    @mock.patch.object(compute_cmd.service, 'launch')
    @mock.patch.object(compute_cmd.rpc_service.Service, 'create')
    @mock.patch.object(compute_cmd.zun_service, 'prepare_service')
    @mock.patch.object(compute_cmd.priv_context, 'init')
    @mock.patch('zun.compute.manager.Manager')
    def test_the_machine_the_records_know_is_launched(
            self, mgr, _priv, _prepare, create, launch):
        compute_cmd.main()
        mgr.return_value.know_this_host.assert_called_once_with(
            mock.ANY, use_runtime=False)
        launch.return_value.wait.assert_called_once_with()
