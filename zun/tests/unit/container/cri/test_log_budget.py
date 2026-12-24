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

"""What capsules have printed is held to a size on each node.

A capsule that has finished gives back its VM, its volumes and its
share of the node, and keeps what it printed until it is deleted. With
nothing of the node's left to it there is nothing of the node's to
limit how many such capsules there are, and each keeps up to
cri_log_max_size times cri_log_max_files for each of its containers:
the records a Kubernetes control plane lets pile up before it removes
any are enough to fill a node's disk for everybody on it (2026-12-24).

Past cri_log_budget, what capsules that have given everything back
printed is removed, the one that finished longest ago first, until
the rest fits -- as a kubelet removes the logs of containers that are
gone first when its disk runs short. Asking for the logs of one of
them is answered as gone, not as a capsule that printed nothing.
"""

import os
import tempfile
from unittest import mock

from zun.common import consts
from zun.common import exception
from zun.compute import node_files
import zun.conf
from zun.container.cri import driver as cri_driver
from zun.container.cri import logfiles
from zun.tests import base

CONF = zun.conf.CONF
MIB = 1024 * 1024


def _uuid(n):
    return '00000000-0000-4000-8000-%012d' % n


class TestLogBudget(base.TestCase):

    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(__import__('shutil').rmtree, self.root, True)
        self.config(cri_log_root=self.root, cri_log_budget=10)
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.clock = 1000

    def _write(self, uuid, mib, rotated=0):
        for name in ['%s.log' % uuid] + ['%s.log.%d' % (uuid, n + 1)
                                         for n in range(rotated)]:
            path = os.path.join(self.root, name)
            with open(path, 'wb') as f:
                f.truncate(mib * MIB)
            os.utime(path, (self.clock, self.clock))
        self.clock += 100

    def _capsule(self, n, mib, released=True, members=1, rotated=0):
        made = [mock.Mock(uuid=_uuid(n * 10 + m)) for m in range(members)]
        for member in made:
            self._write(member.uuid, mib, rotated)
        return mock.Mock(
            uuid=_uuid(n), containers=made, init_containers=[],
            status_detail=consts.CAPSULE_RELEASED if released else 'exit:0')

    def _kept(self, capsule):
        return sum(os.path.getsize(path) for member in capsule.containers
                   for path in logfiles.oldest_first(self.root, member.uuid))

    def test_within_it_nothing_is_removed(self):
        capsules = [self._capsule(1, 4), self._capsule(2, 4)]

        self.assertEqual([], self.driver.trim_logs(capsules))

        self.assertEqual([4 * MIB, 4 * MIB], [self._kept(c)
                                              for c in capsules])

    def test_with_none_nothing_is_removed(self):
        self.config(cri_log_budget=0)
        capsules = [self._capsule(n, 8) for n in (1, 2, 3)]

        self.assertEqual([], self.driver.trim_logs(capsules))

    def test_past_it_the_one_that_finished_longest_ago_goes_first(self):
        first, second, third = (self._capsule(n, 4) for n in (1, 2, 3))

        trimmed = self.driver.trim_logs([third, first, second])

        self.assertEqual([first.uuid], trimmed)
        self.assertEqual([0, 4 * MIB, 4 * MIB],
                         [self._kept(c) for c in (first, second, third)])

    def test_until_what_is_left_fits(self):
        capsules = [self._capsule(n, 4) for n in (1, 2, 3, 4)]

        trimmed = self.driver.trim_logs(capsules)

        self.assertEqual([c.uuid for c in capsules[:2]], trimmed)

    def test_all_of_a_capsule_goes_together(self):
        """Members, and the files each has put aside."""
        first = self._capsule(1, 2, members=2, rotated=1)
        second = self._capsule(2, 4)

        self.driver.trim_logs([first, second])

        self.assertEqual(0, self._kept(first))
        self.assertEqual(4 * MIB, self._kept(second))

    def test_one_that_still_holds_something_keeps_what_it_printed(self):
        """Running, or stopped and to be started again."""
        held = self._capsule(1, 8, released=False)
        released = self._capsule(2, 4)

        trimmed = self.driver.trim_logs([held, released])

        self.assertEqual([released.uuid], trimmed)
        self.assertEqual(8 * MIB, self._kept(held))

    def test_what_nothing_here_accounts_for_is_counted_and_left(self):
        """A container of its own, one being made: the disk is one."""
        self._write(_uuid(999), 8)
        released = self._capsule(2, 4)

        self.driver.trim_logs([released])

        self.assertEqual(0, self._kept(released))
        self.assertTrue(os.path.exists(
            logfiles.current(self.root, _uuid(999))))

    def test_its_logs_are_then_gone_and_not_empty(self):
        capsule = self._capsule(1, 12)
        member = capsule.containers[0]
        self.driver.trim_logs([capsule])

        exc = self.assertRaises(exception.LogsRemoved,
                                self.driver.show_logs, None, member)

        self.assertEqual(410, exc.code)
        self.assertIn('were removed', str(exc))

    def test_one_that_printed_nothing_is_still_empty(self):
        member = mock.Mock(uuid=_uuid(5))

        self.assertEqual(b'', self.driver.show_logs(None, member))

    def test_one_that_printed_nothing_has_nothing_to_remove(self):
        """Its file is there and empty, and its logs are not "removed"."""
        quiet = self._capsule(1, 0)
        self._write(_uuid(999), 12)

        self.assertEqual([], self.driver.trim_logs([quiet]))

        self.assertEqual(
            b'', self.driver.show_logs(None, quiet.containers[0]))

    def test_it_is_not_trimmed_twice(self):
        capsule = self._capsule(1, 12)
        self.driver.trim_logs([capsule])
        self._write(_uuid(999), 12)

        self.assertEqual([], self.driver.trim_logs([capsule]))

    def test_what_marks_it_goes_with_the_container(self):
        capsule = self._capsule(1, 12)
        member = capsule.containers[0]
        self.driver.trim_logs([capsule])

        logfiles.remove(self.root, member.uuid)

        self.assertEqual([], os.listdir(self.root))

    def test_and_with_a_container_nobody_has_a_record_of(self):
        capsule = self._capsule(1, 12)
        self.driver.trim_logs([capsule])

        found = node_files.unclaimed(self.root, node_files.LOG_FILE,
                                     set(), 0)

        self.assertEqual(1, len(found))


class TestTheSyncHoldsToIt(base.TestCase):

    def setUp(self):
        super().setUp()
        from zun.compute import manager
        self.manager = manager.Manager.__new__(manager.Manager)
        self.manager.capsule_driver = mock.Mock()

    def test_it_asks_the_capsule_driver(self):
        self.manager._trim_capsule_logs(['a', 'b'])

        self.manager.capsule_driver.trim_logs.assert_called_once_with(
            ['a', 'b'])

    def test_a_driver_with_no_such_thing_is_not_asked(self):
        self.manager.capsule_driver = object()

        self.manager._trim_capsule_logs(['a'])

    def test_what_goes_wrong_in_it_does_not_end_the_sync(self):
        self.manager.capsule_driver.trim_logs.side_effect = OSError('no')

        self.manager._trim_capsule_logs(['a'])
