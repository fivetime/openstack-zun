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

"""A container's disk holds its image.

The disk a container asks for was what it may write, over an image of
any size: the image took room on the node that nobody had asked for,
that no quota counted and that the scheduler did not know of, so a
node could be chosen for a container whose image did not fit on it.

With disk_holds_image a container's disk is its image and what it
writes, as the root disk of a server holds its image. The image is
counted as its layers are sent -- the size a registry shows for it,
which its owner can read before asking -- and not as they come to on
the node, which nobody can know without unpacking them: the difference
is the node's, as is what layers shared between images save it. An
image that is not smaller than the disk is refused before it is
pulled, with what to ask for.
"""

from unittest import mock

from zun.common import exception
from zun.container.cri import driver as cri_driver
from zun.container.docker import driver as docker_driver
from zun.image import guard
from zun import objects
from zun.tests.unit.image import test_guard

GiB = guard.GiB
REF = test_guard.REF


def _container(disk=6, cls=objects.Container):
    return mock.Mock(spec=cls, disk=disk, project_id='p')


class TestRoom(test_guard.GuardTestCase):

    def test_off_a_disk_is_not_asked_to_hold_an_image(self):
        self.assertIsNone(guard.room(_container()))

    def test_on_it_is_what_the_container_asked_for(self):
        self.config(disk_holds_image=True)
        self.assertEqual(6 * GiB, guard.room(_container()))

    def test_one_with_no_size_holds_whatever(self):
        self.config(disk_holds_image=True)
        self.assertIsNone(guard.room(_container(disk=None)))

    def test_a_capsule_s_own_image_is_the_operator_s(self):
        self.config(disk_holds_image=True)
        self.assertIsNone(guard.room(_container(cls=objects.Capsule)))


class TestPulling(test_guard.GuardTestCase):

    def test_an_image_that_fits_is_pulled_and_its_size_given(self):
        with guard.pulling(self.driver, 'p', REF, lambda: 5 * GiB,
                           room=6 * GiB) as packed:
            pass
        self.assertEqual(5 * GiB, packed)

    def test_one_as_large_as_the_disk_is_refused_before_the_pull(self):
        pulled = []
        with self.assertRaises(exception.ImageLargerThanDisk) as raised:
            with guard.pulling(self.driver, 'p', REF, lambda: 6 * GiB,
                               room=6 * GiB):
                pulled.append(1)
        self.assertEqual([], pulled)
        self.assertEqual(
            'The image could not be pulled: it is 6.0 GiB compressed, and '
            'the disk of 6 GiB asked for holds the image and what the '
            'container writes. Ask for 7 GiB or more',
            str(raised.exception))
        self.assertIsInstance(raised.exception, exception.ImagePullRefused)

    def test_what_to_ask_for_is_more_than_the_image(self):
        with self.assertRaises(exception.ImageLargerThanDisk) as raised:
            with guard.pulling(self.driver, 'p', REF,
                               lambda: 5 * GiB + 300 * 1024 ** 2,
                               room=2 * GiB):
                pass
        self.assertIn('it is 5.3 GiB compressed', str(raised.exception))
        self.assertIn('Ask for 6 GiB or more', str(raised.exception))

    def test_its_size_is_asked_for_once(self):
        size = mock.Mock(return_value=GiB)
        with guard.pulling(self.driver, 'p', REF, size, room=6 * GiB):
            pass
        size.assert_called_once_with()

    def test_with_no_room_named_nothing_is_held_to_it(self):
        with guard.pulling(self.driver, 'p', REF,
                           lambda: 9 * GiB) as packed:
            pass
        self.assertIsNone(packed)

    def test_an_image_of_unknown_size_is_pulled(self):
        """From no cache: nothing says its size before it is here."""
        with guard.pulling(self.driver, 'p', REF, room=6 * GiB) as packed:
            pass
        self.assertIsNone(packed)

    def test_the_quota_for_one_image_is_said_first(self):
        with mock.patch.object(guard, '_limit', return_value=2):
            with self.assertRaises(exception.ImageTooLarge):
                with guard.pulling(self.driver, 'p', REF, lambda: 9 * GiB,
                                   room=6 * GiB):
                    pass


class TestWhatIsLeftToWrite(test_guard.GuardTestCase):

    def test_off_all_of_the_disk(self):
        self.assertEqual(6 * GiB, guard.writable(_container(), 5 * GiB))

    def test_on_what_the_image_leaves(self):
        self.config(disk_holds_image=True)
        self.assertEqual(GiB, guard.writable(_container(), 5 * GiB))

    def test_on_and_of_unknown_size_all_of_it(self):
        self.config(disk_holds_image=True)
        self.assertEqual(6 * GiB, guard.writable(_container(), None))

    def test_with_no_disk_there_is_nothing_to_say(self):
        self.config(disk_holds_image=True)
        self.assertIsNone(guard.writable(_container(disk=None), GiB))

    def test_what_is_left_is_whole_blocks(self):
        self.config(disk_holds_image=True)
        left = guard.writable(_container(), 28806714)

        self.assertEqual(0, left % 4096)
        self.assertTrue(0 <= 6 * GiB - 28806714 - left < 4096)


class TestTheRuntimesAreTold(test_guard.GuardTestCase):

    def setUp(self):
        super().setUp()
        self.config(disk_holds_image=True)

    def test_docker(self):
        self.assertEqual(
            {'size': str(GiB)},
            docker_driver.DockerDriver._storage_opt(
                _container(), {'packed_size': 5 * GiB}))

    def test_docker_of_an_image_of_unknown_size(self):
        self.assertEqual(
            {'size': '6G'},
            docker_driver.DockerDriver._storage_opt(_container(), {}))

    def test_cri(self):
        driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        container = _container()
        guard.note_packed(container, 5 * GiB)
        with mock.patch.object(driver, 'node_support_disk_quota',
                               return_value=True):
            self.assertEqual(
                {cri_driver.MAX_SIZE_LABEL: str(GiB)},
                driver._snapshot_annotations(container))

    def test_cri_of_an_image_of_unknown_size(self):
        driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        with mock.patch.object(driver, 'node_support_disk_quota',
                               return_value=True):
            self.assertEqual(
                {cri_driver.MAX_SIZE_LABEL: str(6 * GiB)},
                driver._snapshot_annotations(_container()))


class _Images(object):
    """A cache that has the image, of a size."""

    def __init__(self, size):
        self.found = mock.Mock(ref=REF, host='harbor.example.com',
                               username='u', password='p', present=True,
                               size=lambda: size)

    def locate(self, container, registry, name=None):
        import contextlib
        return contextlib.nullcontext(self.found)


class TestWhoPullsSaysTheRoom(test_guard.GuardTestCase):

    def setUp(self):
        super().setUp()
        self.config(disk_holds_image=True)
        for target in ('zun.image.cache.for_container',
                       'zun.image.cache.registry_of'):
            patch = mock.patch(target)
            setattr(self, target.rpartition('.')[2], patch.start())
            self.addCleanup(patch.stop)

    def test_cri_keeps_the_size_for_the_container_it_makes(self):
        self.for_container.return_value = _Images(5 * GiB)
        driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        driver.image_disk_path = lambda: '/images'
        driver.local_image_id = lambda ref: None
        container = _container()
        with mock.patch.object(driver, '_pull_image_ref') as pull:
            driver._pull_image(None, container)
        pull.assert_called_once()
        self.assertEqual(5 * GiB, guard.packed(container))

    def test_cri_does_not_pull_what_the_disk_cannot_hold(self):
        self.for_container.return_value = _Images(7 * GiB)
        driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        with mock.patch.object(driver, '_pull_image_ref') as pull:
            self.assertRaises(exception.ImageLargerThanDisk,
                              driver._pull_image, None, _container())
        pull.assert_not_called()

    def test_docker_is_handed_the_size_with_the_image(self):
        from zun.compute import manager
        self.for_container.return_value = _Images(5 * GiB)
        container = _container()
        container.image_driver, container.registry = 'docker', None
        self.driver.pull_image.return_value = ({'path': None}, True)
        image, _loaded = manager.Manager._pull_image(
            None, container, self.driver, 'ghcr.io/org/app', 'v1', 'always')
        self.assertEqual(5 * GiB, image['packed_size'])

    def test_docker_does_not_pull_what_the_disk_cannot_hold(self):
        from zun.compute import manager
        self.for_container.return_value = _Images(6 * GiB)
        container = _container()
        container.image_driver, container.registry = 'docker', None
        self.assertRaises(
            exception.ImageLargerThanDisk, manager.Manager._pull_image,
            None, container, self.driver, 'ghcr.io/org/app', 'v1', 'always')
        self.driver.pull_image.assert_not_called()
