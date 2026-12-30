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

"""What a host still has connected of a volume that was moved from it.

A move ends the old host's attachment in Cinder and nothing on the host:
it is taken to be without power, and power takes the device with it. A
host that was only thought to be off is back with the device still
mapped. Nothing writes to it, but the backend counts it as a client, and
the volume cannot be deleted while it is one.

So the move keeps which volumes the host had, and the host, when it is
back, lets them go before it says it is clean.
"""

from unittest import mock

from oslo_serialization import jsonutils

from zun.compute import manager
from zun.db import api as dbapi
from zun import objects
from zun.tests import base
from zun.tests.unit.compute import test_a_capsule_is_moved as moved
from zun.tests.unit.compute import test_a_host_says_when_it_is_clean as clean
from zun.volume import left_behind

HOST = clean.HOST


def _connection(volume_id, kind='rbd'):
    return jsonutils.dumps({
        'driver_volume_type': kind,
        'data': {'name': 'volumes/volume-%s' % volume_id,
                 'device_path': '/dev/rbd3'},
        'connector': {'host': moved.OFF}})


class TestTheMoveKeepsWhatTheHostHad(moved._Base):

    def _kept(self):
        return dbapi.volumes_of_moves(
            self.context, dbapi.moves_left_on(self.context, moved.OFF))

    def _volume_connected(self, kind='rbd'):
        volume = self._volume()
        # By its own id: the fixture's default is not this volume's.
        row = objects.Volume.get_by_id(self.context, volume['id'])
        row.connection_info = _connection(row.cinder_volume_id, kind)
        row.save(self.context)
        return row.cinder_volume_id

    def test_the_volumes_it_had_connected(self):
        self._off()
        volume_id = self._volume_connected()

        self.mover.take(self.context, self._capsule())

        self.assertEqual(
            [{'volume': volume_id, 'type': 'rbd',
              'name': 'volumes/volume-%s' % volume_id}],
            self._kept())

    def test_kept_before_any_is_let_go(self):
        self._off()
        volume_id = self._volume_connected()
        kept = []
        self.cinder.release_from_a_host_that_is_off.side_effect = \
            lambda volmap: kept.extend(self._kept()) or True

        self.mover.take(self.context, self._capsule())

        self.assertEqual([volume_id], [one['volume'] for one in kept])

    def test_a_second_try_keeps_what_the_first_wrote(self):
        self._off()
        volume_id = self._volume_connected()
        move = self.mover.take(self.context, self._capsule())

        # Let go by now: the second try finds nothing connected.
        self.mover._release(self.context, self.uuid, move_uuid=move['uuid'])

        self.assertEqual([volume_id],
                         [one['volume'] for one in self._kept()])

    def test_one_that_had_none_keeps_none(self):
        self._off()
        self.mover.take(self.context, self._capsule())
        self.assertEqual([], self._kept())

    def test_what_is_kept_is_not_shown(self):
        self._off()
        self._volume_connected()
        move = self.mover.take(self.context, self._capsule())
        self.assertNotIn('source_volumes', move)


class TestTheHostLetsThemGo(base.TestCase):

    VOLUME = 'c11f73ec-b088-4af2-b50c-469c3a8dc358'

    def setUp(self):
        super().setUp()
        self.kept = [{'volume': self.VOLUME, 'type': 'rbd',
                      'name': 'volumes/volume-' + self.VOLUME}]
        self.devices = [('/dev/rbd0', 'volumes', 'volume-of-another'),
                        ('/dev/rbd2', 'volumes', 'volume-' + self.VOLUME),
                        ('/dev/rbd5', 'other', 'volume-' + self.VOLUME)]
        self.mounts = []
        self.here = []
        for name, value in (
                ('_mapped', lambda: list(self.devices)),
                ('_mounted', lambda: list(self.mounts))):
            patch = mock.patch.object(left_behind, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(left_behind.utils, 'execute')
        self.execute = patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(
            left_behind.objects.VolumeMapping, 'list_by_cinder_volume',
            lambda ctx, volume: list(self.here))
        patch.start()
        self.addCleanup(patch.stop)

    def _let_go(self):
        return left_behind.let_go('ctx', HOST, self.kept)

    def _mapping(self, host=HOST, waiting=False):
        mapping = mock.Mock()
        mapping.host = host
        mapping.connection_info = None if waiting else '{}'
        return mapping

    def test_the_device_of_that_volume_and_no_other(self):
        self.assertEqual(0, self._let_go())
        self.execute.assert_called_once_with('rbd', 'unmap', '/dev/rbd2',
                                             run_as_root=True)

    def test_none_mapped_is_none_left(self):
        self.devices = self.devices[:1]
        self.assertEqual(0, self._let_go())
        self.execute.assert_not_called()

    def test_one_that_will_not_go_is_left(self):
        self.execute.side_effect = RuntimeError('rbd: sysfs write failed')
        self.assertEqual(1, self._let_go())

    def test_not_one_a_container_here_holds(self):
        # Moved back, or attached by another on this host.
        self.here = [self._mapping()]
        self.assertEqual(0, self._let_go())
        self.execute.assert_not_called()

    def test_one_held_on_another_host_is_let_go_here(self):
        self.here = [self._mapping(host='node-2')]
        self._let_go()
        self.execute.assert_called_once()

    def test_what_it_is_mounted_at_for_containers_is_taken_off_first(self):
        CONF = left_behind.CONF
        CONF.set_override('volume_dir', '/var/lib/zun/mnt', group='volume')
        self.mounts = [('/dev/rbd2', '/var/lib/zun/mnt/abc'),
                       ('/dev/rbd0', '/var/lib/zun/mnt/def')]
        self._let_go()
        self.assertEqual(
            [mock.call('umount', '/var/lib/zun/mnt/abc', run_as_root=True),
             mock.call('rbd', 'unmap', '/dev/rbd2', run_as_root=True)],
            self.execute.mock_calls)

    def test_mounted_elsewhere_it_is_left_to_whoever_mounted_it(self):
        self.mounts = [('/dev/rbd2', '/mnt/somebody')]
        self.assertEqual(1, self._let_go())
        self.execute.assert_not_called()

    def test_a_volume_twice_is_let_go_once(self):
        self.kept = self.kept * 2
        self._let_go()
        self.execute.assert_called_once()

    def test_a_kind_it_cannot_find_here_does_not_keep_the_host_out(self):
        self.kept = [{'volume': self.VOLUME, 'type': 'iscsi', 'name': None}]
        self.assertEqual(0, self._let_go())
        self.execute.assert_not_called()


class TestItIsCleanOnlyThen(clean.TestWhenItSaysSo):

    def _manager(self, failed=0, left=0):
        mgr = super()._manager(failed)
        mgr._moved_volumes_are_let_go = \
            lambda ctx, ids: manager.Manager._moved_volumes_are_let_go(
                mgr, ctx, ids)
        patch = mock.patch.object(dbapi, 'volumes_of_moves',
                                  return_value=['kept'])
        self.kept = patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(manager.left_behind, 'let_go',
                                  return_value=left)
        self.let_go = patch.start()
        self.addCleanup(patch.stop)
        return mgr

    def test_the_volumes_of_those_moves_are_let_go(self):
        self._round(self._manager())
        self.kept.assert_called_once_with('ctx', [7])
        self.let_go.assert_called_once_with('ctx', HOST, ['kept'])

    def test_not_when_a_volume_would_not_go(self):
        self._silent(self._manager(left=1))

    def test_not_when_they_cannot_be_looked_for(self):
        mgr = self._manager()
        self.let_go.side_effect = RuntimeError('no database')
        self._silent(mgr)

    def test_no_volume_is_touched_in_a_rehearsal(self):
        left_behind.CONF.set_override('reclaim_orphan_containers_dry_run',
                                      True, group='compute')
        self._round(self._manager())
        self.let_go.assert_not_called()

    def test_nor_while_a_sandbox_would_not_go(self):
        # What holds the device open is still there.
        self._round(self._manager(failed=1))
        self.let_go.assert_not_called()
