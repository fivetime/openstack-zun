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

"""An image the node lost between its pull and the create is pulled again.

Between the two the image is on the node with no container to its name,
which is what a collector of unused images removes (2026-12-21, one that
runs every five minutes took a create's image three seconds after its
pull).
"""

from unittest import mock

from zun.common import exception
from zun.compute import manager
import zun.conf
from zun import objects
from zun.tests import base
from zun.tests.unit.container.fake_driver import FakeDriver
from zun.tests.unit.db import utils

_GONE = exception.DockerError(
    'Docker internal error: 404 Client Error for http+docker://localhost/'
    'v1.44/containers/create?name=zun-x: Not Found ("No such image: '
    'registry.test/library/busybox@sha256:60b3")')


class TestImageGone(base.TestCase):

    def setUp(self):
        super(TestImageGone, self).setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        zun.conf.CONF.set_override('capsule_driver', 'fake')
        p = mock.patch('zun.scheduler.client.report.SchedulerReportClient')
        p.start()
        self.addCleanup(p.stop)
        self.manager = manager.Manager()
        self.container = objects.Container(
            self.context, **utils.get_test_container(image='busybox'))
        for target, name in ((objects.Container, 'save'),
                             (FakeDriver, 'create'),
                             (manager.Manager, '_pull_image'),
                             (manager.Manager, '_fail_container')):
            p = mock.patch.object(target, name)
            setattr(self, name.lstrip('_'), p.start())
            self.addCleanup(p.stop)
        self.pull_image.return_value = (
            {'image': 'busybox', 'path': None, 'driver': 'docker',
             'repo': 'busybox', 'tag': 'latest'}, True)
        p = mock.patch.object(FakeDriver, 'pulls_own_images', False,
                              create=True)
        p.start()
        self.addCleanup(p.stop)

    def _create(self):
        return self.manager._do_container_create_base(
            self.context, self.container, [], {})

    def test_it_is_pulled_again_and_the_container_made(self):
        self.create.side_effect = [_GONE, self.container]

        self.assertIs(self.container, self._create())

        self.assertEqual(2, self.pull_image.call_count)
        self.assertEqual(2, self.create.call_count)
        self.fail_container.assert_not_called()

    def test_the_second_is_asked_for_what_the_first_was(self):
        # The driver takes the networks off the list it is given as it
        # goes: handed the same list twice, the second found it empty.
        seen = []

        def create(context, container, image, networks, volumes):
            seen.append((list(networks), dict(volumes)))
            networks.pop()
            volumes.clear()
            if len(seen) == 1:
                raise _GONE
            return container
        self.create.side_effect = create

        self.manager._do_container_create_base(
            self.context, self.container, [{'network': 'n'}], {'v': 1})

        self.assertEqual(([{'network': 'n'}], {'v': 1}), seen[1])

    def test_once(self):
        self.create.side_effect = [_GONE, _GONE]

        self.assertRaises(exception.DockerError, self._create)

        self.assertEqual(2, self.pull_image.call_count)
        self.assertEqual(2, self.create.call_count)
        self.fail_container.assert_called_once()

    def test_another_refusal_is_not_tried_again(self):
        self.create.side_effect = exception.DockerError('no such network')

        self.assertRaises(exception.DockerError, self._create)

        self.assertEqual(1, self.pull_image.call_count)
        self.assertEqual(1, self.create.call_count)

    def test_not_where_the_driver_pulls_for_itself(self):
        self.create.side_effect = [_GONE, self.container]
        with mock.patch.object(FakeDriver, 'pulls_own_images', True,
                               create=True):
            self.assertRaises(exception.DockerError, self._create)

        self.pull_image.assert_not_called()
        self.assertEqual(1, self.create.call_count)
