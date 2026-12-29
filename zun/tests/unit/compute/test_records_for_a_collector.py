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

"""What a node holds is written down for a collector that asks nobody.

A meter polled through the API and this service stops when this service
does, and so does what it announces: both ways of knowing what a tenant
holds went at once. nova-compute leaves what a collector needs in the
hypervisor's own definition of an instance, to be read on the node with
nova-compute stopped. These files are that for a container.
"""

import json
import os
import stat
import tempfile
from unittest import mock

from zun.compute import records
from zun.tests import base

HOST = 'node-1'


def _entry(uuid='u-1', **more):
    entry = {'uuid': uuid, 'container_type': 'container', 'host': HOST,
             'project_id': 'p', 'status': 'Running',
             'allocation': {'cpu': 1.0, 'memory_mb': 512, 'disk_gb': 10},
             'allocation_counts': True}
    entry.update(more)
    return entry


class TestARecord(base.TestCase):

    def setUp(self):
        super(TestARecord, self).setUp()
        self.dir = os.path.join(tempfile.mkdtemp(), 'records')
        self.records = records.Records(self.dir, HOST)

    def _read(self, uuid='u-1'):
        with open(os.path.join(self.dir, uuid + '.json')) as f:
            return json.load(f)

    def test_says_what_the_api_says_and_when_it_was_written(self):
        self.records.write(_entry())

        written = self._read()
        self.assertEqual(records.SCHEMA, written.pop('schema'))
        self.assertTrue(written.pop('recorded_at'))
        self.assertEqual(_entry(), written)

    def test_can_be_read_by_another_user_and_written_by_none(self):
        self.records.write(_entry())

        self.assertEqual(
            0o755, stat.S_IMODE(os.stat(self.dir).st_mode))
        self.assertEqual(0o644, stat.S_IMODE(
            os.stat(os.path.join(self.dir, 'u-1.json')).st_mode))

    def test_the_way_to_it_is_open_whatever_the_services_umask(self):
        # Under /run it is made anew after every boot, parents and all,
        # and the collector is another user.
        top = tempfile.mkdtemp()
        where = os.path.join(top, 'zun', 'metering')
        before = os.umask(0o077)
        self.addCleanup(os.umask, before)

        records.Records(where, HOST).write(_entry())

        for made in (os.path.join(top, 'zun'), where):
            self.assertEqual(0o755, stat.S_IMODE(os.stat(made).st_mode))
        self.assertEqual(0o644, stat.S_IMODE(
            os.stat(os.path.join(where, 'u-1.json')).st_mode))

    def test_a_directory_that_is_there_is_never_made_again(self):
        # A collector has it mounted: one made again is not the one it
        # sees.
        self.records.write(_entry())
        was = os.stat(self.dir).st_ino

        self.records.remove('u-1')
        self.records.settle(self.records.begin(), [], 60)
        self.records.write(_entry())

        self.assertEqual(was, os.stat(self.dir).st_ino)

    def test_is_whole_or_not_there(self):
        # Written beside it and moved into place, having reached the disk:
        # a reader never finds half of one, nor an empty one after a
        # power cut.
        with mock.patch.object(records.os, 'fsync') as fsync, \
                mock.patch.object(records.os, 'replace',
                                  side_effect=OSError('no')):
            self.assertFalse(self.records.write(_entry()))

        self.assertTrue(fsync.called)
        self.assertEqual([], [n for n in os.listdir(self.dir)
                              if n.endswith('.json')])

    def test_is_left_alone_while_nothing_in_it_changes(self):
        self.records.write(_entry())
        first = self._read()['recorded_at']

        self.assertFalse(self.records.write(_entry()))
        self.assertEqual(first, self._read()['recorded_at'])
        self.assertTrue(self.records.write(_entry(status='Stopped')))
        self.assertEqual('Stopped', self._read()['status'])

    def test_of_one_that_holds_nothing_stays_and_says_so(self):
        self.records.write(_entry(allocation_counts=False))

        self.assertIs(False, self._read()['allocation_counts'])

    def test_is_not_kept_of_what_is_on_another_node(self):
        self.records.write(_entry())

        self.assertFalse(self.records.write(_entry(host='node-2')))
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'u-1.json')))

    def test_goes_when_what_it_is_of_goes(self):
        self.records.write(_entry())

        self.records.remove('u-1')
        self.records.remove('u-1')

        self.assertEqual([], os.listdir(self.dir))

    def test_a_failure_to_write_is_not_the_callers(self):
        with mock.patch.object(records.os, 'open',
                               side_effect=OSError('full')):
            self.assertFalse(self.records.write(_entry()))


class TestSettlingThemByTheDatabase(base.TestCase):

    def setUp(self):
        super(TestSettlingThemByTheDatabase, self).setUp()
        self.dir = os.path.join(tempfile.mkdtemp(), 'records')
        self.records = records.Records(self.dir, HOST)

    def _names(self):
        return sorted(os.listdir(self.dir))

    def test_adds_what_is_missing_and_drops_what_is_gone(self):
        self.records.write(_entry('u-old'))
        began = self.records.begin()

        self.records.settle(began, [_entry('u-1'), _entry('u-2')], 60)

        self.assertEqual(['_node.json', 'u-1.json', 'u-2.json'],
                         self._names())

    def test_says_which_node_this_is_and_when_it_was_last_done(self):
        self.records.settle(self.records.begin(), [], 60)

        with open(os.path.join(self.dir, '_node.json')) as f:
            node = json.load(f)
        self.assertEqual(HOST, node['host'])
        self.assertEqual(60, node['interval'])
        self.assertEqual(records.SCHEMA, node['schema'])
        self.assertTrue(node['synced_at'])

    def test_does_not_bring_back_one_removed_while_it_was_under_way(self):
        # The list was read, then the container was deleted, then the
        # list was written out: a record left behind would be sampled
        # after the container's end and open its resource again.
        self.records.write(_entry('u-1'))
        began = self.records.begin()
        self.records.remove('u-1')

        self.records.settle(began, [_entry('u-1')], 60)

        self.assertEqual(['_node.json'], self._names())

    def test_leaves_what_is_not_a_record_of_its_own(self):
        os.makedirs(self.dir, exist_ok=True)
        for name in ('notes.txt', '.u-9.json.tmp'):
            with open(os.path.join(self.dir, name), 'w') as f:
                f.write('x')

        self.records.settle(self.records.begin(), [], 60)

        self.assertIn('notes.txt', self._names())
        # A write that never finished, from before this service started.
        self.assertNotIn('.u-9.json.tmp', self._names())

    def test_one_written_after_a_restart_is_compared_with_the_file(self):
        self.records.write(_entry())
        again = records.Records(self.dir, HOST)

        self.assertFalse(again.write(_entry()))


class TestWhereThereAreNone(base.TestCase):

    def test_nothing_is_written_unless_a_directory_is_named(self):
        self.assertIsNone(records.for_host(HOST))

    def test_the_directory_named_is_the_one_used(self):
        where = os.path.join(tempfile.mkdtemp(), 'r')
        self.config(record_dir=where, group='metering')

        self.assertEqual(where, records.for_host(HOST).directory)


def _obj(uuid, kind=None, host=HOST, **kw):
    obj = mock.Mock(uuid=uuid, labels={'metering.x': '1', 'mine': 'no'},
                    memory='512', cpu=1.0, disk=10, project_id='p-1',
                    user_id='u-1', image='img', runtime='runc',
                    status='Running', started_at=None, host=host,
                    container_type=kind)
    obj.name = uuid
    for k, v in kw.items():
        setattr(obj, k, v)
    return obj


class TestTheNodesServiceKeepingThem(base.TestCase):

    def setUp(self):
        super(TestTheNodesServiceKeepingThem, self).setUp()
        from zun.common import consts
        from zun.compute import manager
        self.manager = manager
        self.dir = os.path.join(tempfile.mkdtemp(), 'records')
        self.mgr = manager.Manager.__new__(manager.Manager)
        self.mgr.host = HOST
        self.mgr._records = records.Records(self.dir, HOST)
        self.mgr._last_report = {}
        self.plain = _obj('c-1')
        self.child = _obj('cc-1', kind=consts.TYPE_CAPSULE_CONTAINER,
                          capsule_id=7)
        self.capsule = _obj('cap-1', kind=consts.TYPE_CAPSULE,
                            containers=[self.child], init_containers=[])
        for target, value in (
                ('zun.objects.Container.list_by_host', [self.plain]),
                ('zun.objects.Capsule.list_by_host', [self.capsule])):
            p = mock.patch(target, return_value=value)
            self.addCleanup(p.stop)
            p.start()

    def _names(self):
        return sorted(n for n in os.listdir(self.dir) if n != '_node.json')

    def _read(self, uuid):
        with open(os.path.join(self.dir, uuid + '.json')) as f:
            return json.load(f)

    def test_a_save_is_written_down_as_the_stats_describe_it(self):
        self.mgr._keep_record('saved', self.plain)

        written = self._read('c-1')
        for key in ('schema', 'recorded_at'):
            written.pop(key)
        self.assertEqual(self.mgr._describe(self.plain, 'container'),
                         written)
        self.assertEqual({'metering.x': '1'}, written['labels'])

    def test_a_capsule_is_written_down_and_its_containers_are_not(self):
        self.mgr._keep_record('saved', self.capsule)

        self.assertEqual(['cap-1.json'], self._names())
        self.assertEqual(['cc-1'], self._read('cap-1')['children'])

    def test_a_save_of_its_container_writes_the_capsule_again(self):
        # Whether a capsule holds anything goes by whether one of its
        # containers has started, which is written to the container.
        self.capsule.status = 'Creating'
        self.mgr._keep_record('saved', self.capsule)
        self.assertIs(False, self._read('cap-1')['allocation_counts'])
        self.child.started_at = 'now'

        with mock.patch.object(self.manager.notifications, '_capsule_of',
                               return_value=self.capsule):
            self.mgr._keep_record('saved', self.child)

        self.assertEqual(['cap-1.json'], self._names())
        self.assertIs(True, self._read('cap-1')['allocation_counts'])

    def test_one_that_is_not_on_this_node_has_none(self):
        self.mgr._keep_record('saved', self.plain)
        self.plain.host = None

        self.mgr._keep_record('saved', self.plain)

        self.assertEqual([], self._names())

    def test_its_record_goes_before_its_row_does(self):
        self.mgr._keep_record('saved', self.plain)

        self.mgr._keep_record('removing', self.plain)

        self.assertEqual([], self._names())

    def test_whatever_goes_wrong_is_not_the_savers(self):
        with mock.patch.object(self.mgr, '_describe',
                               side_effect=ValueError('odd')):
            self.mgr._keep_record('saved', self.plain)

    def test_they_are_put_right_by_the_database_when_due(self):
        self.mgr._records.write(dict(
            self.mgr._describe(_obj('c-gone'), 'container')))

        self.mgr._settle_records(mock.sentinel.ctx)

        self.assertEqual(['c-1.json', 'cap-1.json'], self._names())
        self.assertTrue(os.path.exists(os.path.join(self.dir,
                                                    '_node.json')))

    def test_nothing_is_dropped_while_the_database_cannot_be_read(self):
        self.mgr._records.write(dict(
            self.mgr._describe(_obj('c-kept'), 'container')))
        self.capsule_patch = mock.patch(
            'zun.objects.Capsule.list_by_host',
            side_effect=RuntimeError('database gone'))
        self.capsule_patch.start()
        self.addCleanup(self.capsule_patch.stop)

        self.mgr._settle_records(mock.sentinel.ctx)

        self.assertEqual(['c-kept.json'], self._names())
        self.assertFalse(os.path.exists(os.path.join(self.dir,
                                                     '_node.json')))

    def test_without_a_directory_nothing_is_done(self):
        self.mgr._records = None

        self.mgr._keep_record('saved', self.plain)
        self.mgr._settle_records(mock.sentinel.ctx)

        self.assertFalse(os.path.exists(self.dir))


class TestWhatTheServiceIsToldOf(base.TestCase):

    def test_a_watcher_hears_of_a_save_and_of_a_removal_before_it(self):
        from zun.objects import container as container_objects
        heard = []
        container_objects.watch('test', lambda *a: heard.append(a))
        self.addCleanup(container_objects.unwatch, 'test')
        obj = mock.sentinel.obj

        container_objects._tell('saved', obj)
        container_objects._tell('removing', obj)

        self.assertEqual([('saved', obj), ('removing', obj)], heard)

    def test_a_watcher_that_fails_does_not_fail_the_save(self):
        from zun.objects import container as container_objects
        container_objects.watch('test', mock.Mock(side_effect=OSError('x')))
        self.addCleanup(container_objects.unwatch, 'test')

        container_objects._tell('saved', mock.sentinel.obj)

    def test_the_row_is_removed_after_the_watcher_was_told(self):
        from zun.objects import container as container_objects
        order = []
        container_objects.watch('test', lambda *a: order.append(a[0]))
        self.addCleanup(container_objects.unwatch, 'test')
        obj = container_objects.Container(self.context, uuid='u-1')
        with mock.patch.object(
                container_objects.dbapi, 'destroy_container',
                side_effect=lambda *a: order.append('row')):
            obj.destroy(self.context)

        self.assertEqual(['removing', 'row'], order)


class TestATimeTheDatabaseKeepsLessOf(base.TestCase):
    """What is written is what the database holds, not what was handed it.

    A start is saved to the microsecond and kept to the second, so the
    file said one time and the API another until the next comparison,
    and a collector reading both changed the resource back and forth
    (testbed, 2026-12-29).
    """

    def setUp(self):
        super(TestATimeTheDatabaseKeepsLessOf, self).setUp()
        import datetime
        from zun.compute import manager
        self.dir = os.path.join(tempfile.mkdtemp(), 'records')
        self.mgr = manager.Manager.__new__(manager.Manager)
        self.mgr.host = HOST
        self.mgr._records = records.Records(self.dir, HOST)
        self.saved = _obj('c-1', started_at=datetime.datetime(
            2026, 12, 29, 23, 34, 24, 869510))
        self.stored = _obj('c-1', started_at=datetime.datetime(
            2026, 12, 29, 23, 34, 25))

    def _started_at(self):
        with open(os.path.join(self.dir, 'c-1.json')) as f:
            return json.load(f)['started_at']

    def test_the_row_is_read_again_and_written_down(self):
        with mock.patch('zun.objects.Container.get_by_uuid',
                        return_value=self.stored) as read:
            self.mgr._keep_record('saved', self.saved)

        self.assertEqual('2026-12-29T23:34:25', self._started_at())
        self.assertEqual('c-1', read.call_args[0][1])

    def test_one_already_as_stored_is_not_read_again(self):
        with mock.patch('zun.objects.Container.get_by_uuid') as read:
            self.mgr._keep_record('saved', self.stored)

        self.assertFalse(read.called)
        self.assertEqual('2026-12-29T23:34:25', self._started_at())

    def test_a_row_that_cannot_be_read_waits_for_the_comparison(self):
        with mock.patch('zun.objects.Container.get_by_uuid',
                        side_effect=RuntimeError('gone')):
            self.mgr._keep_record('saved', self.saved)

        self.assertFalse(os.path.exists(os.path.join(self.dir, 'c-1.json')))
