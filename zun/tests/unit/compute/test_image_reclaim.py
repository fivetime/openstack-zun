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

"""Removing images nothing on a node is using.

A container gets a quota for what it writes; the layers underneath it get
none, and nothing removed them, so a node filled at the pace its tenants
pulled -- and failed for every tenant on it, including the ones who had
pulled nothing.

These tests are mostly about what must *not* be removed.
"""

import time
from unittest import mock

from oslo_utils import timeutils

from zun.compute import manager
from zun.tests import base


def image(image_id, tags=None, size=100, pinned=False):
    return {'id': image_id, 'tags': tags or [], 'size': size,
            'pinned': pinned}


class ReclaimUnusedImagesTest(base.TestCase):

    def setUp(self):
        super(ReclaimUnusedImagesTest, self).setUp()
        self.config(reclaim_unused_images=True,
                    reclaim_unused_images_interval=0,
                    reclaim_unused_images_sweeps=2,
                    group='compute')
        self.manager = manager.Manager.__new__(manager.Manager)
        self.manager._last_report = {}
        self.manager._unused_images = {}
        self.manager.driver = mock.Mock()
        self.manager.capsule_driver = self.manager.driver

    def _sweep(self, images, in_use):
        self.manager.driver.list_local_images.return_value = images
        self.manager.driver.images_in_use.return_value = set(in_use)
        self.manager.reclaim_unused_images({})

    def _removed(self):
        return [c.args[0]
                for c in self.manager.driver.remove_local_image.call_args_list]

    def test_an_image_in_use_is_never_removed(self):
        for _ in range(5):
            self._sweep([image('busy')], in_use=['busy'])

        self.assertEqual([], self._removed())

    def test_a_pinned_image_is_never_removed(self):
        """The runtime says it needs this one; that is not ours to argue."""
        for _ in range(5):
            self._sweep([image('pinned-one', pinned=True)], in_use=[])

        self.assertEqual([], self._removed())

    def test_an_unused_image_survives_the_first_sweep(self):
        """It may belong to a container that does not exist yet."""
        self._sweep([image('fresh')], in_use=[])

        self.assertEqual([], self._removed())

    def test_an_unused_image_goes_after_enough_sweeps(self):
        self._sweep([image('cold')], in_use=[])
        self._sweep([image('cold')], in_use=[])

        self.assertEqual(['cold'], self._removed())

    def test_becoming_used_again_starts_the_count_over(self):
        """A pull followed by a create must not be caught mid-way."""
        self._sweep([image('warming')], in_use=[])
        self._sweep([image('warming')], in_use=['warming'])
        self._sweep([image('warming')], in_use=[])

        self.assertEqual([], self._removed())

    def test_an_image_another_runtime_user_holds_is_kept(self):
        """in_use comes from the runtime, so this is somebody else's.

        The listing loses what was removed, as a real runtime's would, so
        that the sweep after a removal is the one a node actually sees.
        """
        held = [image('theirs'), image('ours')]

        def forget(image_id):
            held[:] = [i for i in held if i['id'] != image_id]
        self.manager.driver.remove_local_image.side_effect = forget

        for _ in range(4):
            self._sweep(list(held), in_use=['theirs'])

        self.assertEqual(['ours'], self._removed())

    def test_nothing_happens_when_it_is_turned_off(self):
        self.config(reclaim_unused_images=False, group='compute')
        for _ in range(4):
            self._sweep([image('cold')], in_use=[])

        self.assertEqual([], self._removed())

    def test_a_node_that_cannot_list_removes_nothing(self):
        self.manager.driver.list_local_images.side_effect = RuntimeError('x')
        self.manager.reclaim_unused_images({})

        self.assertEqual([], self._removed())

    def test_a_failed_removal_is_left_for_the_next_sweep(self):
        self.manager.driver.remove_local_image.side_effect = RuntimeError(
            'in use')
        self._sweep([image('stubborn')], in_use=[])
        self._sweep([image('stubborn')], in_use=[])

        self.assertEqual(['stubborn'], self._removed())
        self.assertIn('stubborn', self.manager._unused_images)

    @staticmethod
    def _not_removed(log):
        return [c for c in log.warning.call_args_list
                if c.args[0].startswith('could not remove unused image')]

    def test_one_that_others_are_built_on_is_no_trouble(self):
        # An image a commit or a build was made from is nobody's image
        # by itself, and the runtime keeps it while what was made from
        # it is there. That is said every sweep and is no fault of the
        # node: it is not for the log an alert watches.
        self.manager.driver.remove_local_image.side_effect = RuntimeError(
            '409 Client Error: Conflict ("conflict: unable to delete '
            'b116e1550744 (cannot be forced) - image has dependent child '
            'images")')
        with mock.patch.object(manager, 'LOG') as log:
            self._sweep([image('base')], in_use=[])
            self._sweep([image('base')], in_use=[])

        self.assertEqual([], self._not_removed(log))
        self.assertEqual(['base'], self._removed())
        # Tried again when what was built on it has gone.
        self.assertIn('base', self.manager._unused_images)

    def test_any_other_failure_is_still_a_warning(self):
        self.manager.driver.remove_local_image.side_effect = RuntimeError(
            'device or resource busy')
        with mock.patch.object(manager, 'LOG') as log:
            self._sweep([image('stubborn')], in_use=[])
            self._sweep([image('stubborn')], in_use=[])

        self.assertEqual(1, len(self._not_removed(log)))

    def test_an_image_that_disappeared_is_forgotten(self):
        self._sweep([image('gone')], in_use=[])
        self._sweep([], in_use=[])

        self.assertEqual({}, self.manager._unused_images)


class ReclaimImagesOfBothDriversTest(base.TestCase):
    """Where containers are docker's and capsules the CRI's, each runtime
    keeps images of its own, and nothing else removes the second one's.
    """

    def setUp(self):
        super().setUp()
        self.config(reclaim_unused_images=True,
                    reclaim_unused_images_interval=0,
                    reclaim_unused_images_sweeps=2,
                    group='compute')
        self.manager = manager.Manager.__new__(manager.Manager)
        self.manager._last_report = {}
        self.manager._unused_images = {}
        self.manager._unused_capsule_images = {}
        self.manager.driver = mock.Mock()
        self.manager.capsule_driver = mock.Mock()
        for drv, name in ((self.manager.driver, 'same'),
                          (self.manager.capsule_driver, 'same')):
            drv.list_local_images.return_value = [
                {'id': name, 'tags': [], 'size': 1}]
            drv.images_in_use.return_value = set()

    def test_the_images_of_capsules_are_reclaimed_too(self):
        self.manager.reclaim_unused_images({})
        self.manager.reclaim_unused_images({})

        self.manager.driver.remove_local_image.assert_called_once_with(
            'same')
        self.manager.capsule_driver.remove_local_image.\
            assert_called_once_with('same')

    def test_each_runtime_counts_for_itself(self):
        """The same image in both: in use in one says nothing of the
        other, and is not what keeps it from going there.
        """
        self.manager.driver.images_in_use.return_value = {'same'}

        self.manager.reclaim_unused_images({})
        self.manager.reclaim_unused_images({})

        self.manager.driver.remove_local_image.assert_not_called()
        self.manager.capsule_driver.remove_local_image.\
            assert_called_once_with('same')

    def test_one_that_cannot_list_does_not_stop_the_other(self):
        self.manager.driver.list_local_images.side_effect = RuntimeError('x')

        self.manager.reclaim_unused_images({})
        self.manager.reclaim_unused_images({})

        self.manager.driver.remove_local_image.assert_not_called()
        self.manager.capsule_driver.remove_local_image.\
            assert_called_once_with('same')

    def test_one_driver_for_both_is_asked_once(self):
        self.manager.capsule_driver = self.manager.driver

        self.manager.reclaim_unused_images({})

        self.manager.driver.list_local_images.assert_called_once_with()


class DiskFullTest(base.TestCase):
    """Nothing waits an hour for a disk that is full in a minute."""

    def setUp(self):
        super().setUp()
        self.config(reclaim_unused_images=True,
                    reclaim_unused_images_interval=3600,
                    image_disk_high_percent=85, image_disk_low_percent=80,
                    group='compute')
        self.manager = manager.Manager.__new__(manager.Manager)
        # The hourly sweep was a moment ago.
        self.manager._last_report = {'images': timeutils.utcnow()}
        self.manager._unused_images = {}
        self.manager._unused_capsule_images = {}
        self.manager._unused_on_full_disk = {}
        self.images = {}
        self.in_use = set()
        self.base = 50
        self.driver = self.manager.driver = mock.Mock()
        self.manager.capsule_driver = self.driver
        self.driver.image_disk_path.return_value = '/images'
        self.driver.list_local_images.side_effect = lambda: [
            image(name, size=size) for name, size in self.images.items()]
        self.driver.images_in_use.side_effect = lambda: self.in_use
        self.driver.remove_local_image.side_effect = (
            lambda name: self.images.pop(name))
        for patch in (
                mock.patch.object(
                    manager.image_guard, 'disk_of',
                    side_effect=lambda path: (
                        0, self.base + sum(self.images.values()))),
                mock.patch.object(manager.image_guard, '_fresh', {})):
            patch.start()
            self.addCleanup(patch.stop)

    def _look(self, times=1):
        for _ in range(times):
            self.manager.reclaim_unused_images({})

    def test_not_below_the_mark(self):
        self.images = {'a': 35}
        self._look(3)
        self.assertEqual({'a': 35}, self.images)
        self.driver.list_local_images.assert_not_called()

    def test_only_as_many_as_it_takes(self):
        self.images = {'a': 3, 'b': 20, 'c': 2, 'd': 12}
        self.in_use = {'b'}
        self._look()
        # It may be of a container that is not there yet.
        self.assertEqual(4, len(self.images))
        self._look()
        self.assertEqual({'a': 3, 'b': 20, 'c': 2}, self.images)

    def test_the_one_unused_for_longest_goes_first(self):
        self.images = {'a': 20, 'b': 10, 'c': 10}
        self.manager._unused_images = {'b': 1}
        self._look(2)
        self.assertEqual({'a': 20, 'c': 10}, self.images)

    def test_one_that_was_just_pulled_stays(self):
        self.images = {'a': 40, 'b': 5}
        manager.image_guard._fresh['a'] = time.monotonic() + 60
        self._look(3)
        self.assertEqual({'a': 40}, self.images)

    def test_one_that_cannot_be_removed_does_not_stop_the_others(self):
        self.images = {'a': 20, 'b': 18}

        def remove(name):
            if name == 'a':
                raise RuntimeError('in use by somebody')
            self.images.pop(name)
        self.driver.remove_local_image.side_effect = remove
        self._look(2)
        self.assertEqual({'a': 20}, self.images)

    def test_nothing_when_it_is_turned_off(self):
        self.config(reclaim_unused_images=False, group='compute')
        self.images = {'a': 40}
        self._look(3)
        self.assertEqual({'a': 40}, self.images)
