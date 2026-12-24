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

"""A show of a container that is being started does not wait for it.

dockerd holds a container's lock for the whole of its start and an
inspect asks for the same lock (daemon/start.go, daemon/inspect.go).
A start is a moment under runc; with a VM to boot and a port to make
it is seven to eleven seconds, every time the restart policy brings
the container back, and `docker logs` of a container that keeps
failing -- an inspect, then the logs -- took nine to seventeen
(production, 2026-12-23).

Asked for, a show gives the runtime a short while and then says what
the record holds -- but only of a container the runtime answered for
a moment ago. Past that the show waits as it always did: a runtime
that has stopped answering must not go on being shown as it was.
"""

from unittest import mock

import requests

from zun.common import consts
from zun.container.docker import driver as docker_driver
from zun.tests.unit.container import base
from zun.tests.unit.objects import utils as obj_utils


class TestShowDoesNotWaitForAStart(base.DriverTestCase):

    def setUp(self):
        super().setUp()
        self.driver = docker_driver.DockerDriver.__new__(
            docker_driver.DockerDriver)
        self.container = obj_utils.get_test_container(
            self.context, status=consts.RESTARTING, container_id='abc')
        self.container.obj_reset_changes()
        self.docker = mock.MagicMock()
        patch = mock.patch.object(docker_driver.docker_utils,
                                  'docker_client')
        client = patch.start()
        self.addCleanup(patch.stop)
        client.return_value.__enter__.return_value = self.docker
        patch = mock.patch.object(self.driver, '_populate_container')
        self.populate = patch.start()
        self.addCleanup(patch.stop)
        self.clock = [1000.0]
        patch = mock.patch.object(docker_driver.time, 'monotonic',
                                  side_effect=lambda: self.clock[0])
        patch.start()
        self.addCleanup(patch.stop)

    def _on(self, wait=1.0, recent=30):
        self.config(show_wait=wait, show_recent=recent, group='docker')

    def _busy(self):
        self.docker._get.side_effect = requests.exceptions.ReadTimeout()

    def test_off_it_asks_as_it_always_did(self):
        self.driver.show_without_waiting(self.context, self.container)

        self.docker.inspect_container.assert_called_once_with('abc')
        self.docker._get.assert_not_called()

    def test_one_never_seen_is_waited_for(self):
        self._on()

        self.driver.show_without_waiting(self.context, self.container)

        self.docker.inspect_container.assert_called_once_with('abc')

    def test_one_seen_a_moment_ago_is_asked_for_a_short_while(self):
        self._on(wait=1.5)
        self.driver.show(self.context, self.container)
        self.clock[0] += 5

        self.driver.show_without_waiting(self.context, self.container)

        self.assertEqual(1.5, self.docker._get.call_args[1]['timeout'])
        self.assertEqual(2, self.populate.call_count)

    def test_a_runtime_busy_with_it_leaves_the_record_as_it_was(self):
        self._on()
        self.driver.show(self.context, self.container)
        self.clock[0] += 5
        self._busy()

        shown = self.driver.show_without_waiting(self.context,
                                                 self.container)

        self.assertIs(self.container, shown)
        self.assertEqual(consts.RESTARTING, shown.status)
        self.assertEqual(set(), shown.obj_what_changed())
        self.assertEqual(1, self.populate.call_count)

    def test_an_answer_that_did_not_come_is_not_an_answer(self):
        """Being told nothing does not make the record a moment old."""
        self._on(recent=30)
        self.driver.show(self.context, self.container)
        self._busy()
        for _ in range(4):
            self.clock[0] += 10
            self.driver.show_without_waiting(self.context, self.container)

        # 40 seconds since the runtime last answered: waited for now.
        self.assertEqual(2, self.docker.inspect_container.call_count)

    def test_one_not_seen_for_a_while_is_waited_for(self):
        self._on(recent=30)
        self.driver.show(self.context, self.container)
        self.clock[0] += 31

        self.driver.show_without_waiting(self.context, self.container)

        self.assertEqual(2, self.docker.inspect_container.call_count)
        self.docker._get.assert_not_called()

    def test_a_plain_show_always_waits(self):
        self._on()
        self.driver.show(self.context, self.container)
        self.clock[0] += 5

        self.driver.show(self.context, self.container)

        self.assertEqual(2, self.docker.inspect_container.call_count)
        self.docker._get.assert_not_called()
