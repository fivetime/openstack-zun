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

"""A start is given longer than the calls somebody waits for.

A dozen started at once on a node are given their networks one after
another, and the last came past the 45 seconds every call had: recorded
as not started, while dockerd went on and started them.
"""

from unittest import mock

from zun.container.docker import driver as docker_driver
from zun.container.docker import utils as docker_utils
from zun.tests import base


class TestAStartThatWaitsItsTurn(base.TestCase):

    def setUp(self):
        super(TestAStartThatWaitsItsTurn, self).setUp()
        self.config(default_timeout=45, group='docker')
        self.config(start_timeout=170, group='docker')
        self.docker = docker_utils.DockerHTTPClient(
            'tcp://127.0.0.1:1', '1.44', 45)
        client = mock.patch.object(docker_utils, 'docker_client')
        client.start().return_value.__enter__.return_value = self.docker
        self.addCleanup(client.stop)
        self.waited = []
        post = mock.patch.object(
            self.docker, 'post', side_effect=self._post)
        post.start()
        self.addCleanup(post.stop)
        for name in ('zun_network', 'held_stop'):
            p = mock.patch.object(docker_driver, name)
            p.start()
            self.addCleanup(p.stop)
        self.driver = docker_driver.DockerDriver.__new__(
            docker_driver.DockerDriver)
        self.driver._sizes_at_start = {}
        for name, said in (('_prepare_passthrough_volumes', None),
                           ('_apply_volume_io_limits', None),
                           ('_assert_wired', None),
                           ('_holds_passthrough', False)):
            setattr(self.driver, name, mock.Mock(return_value=said))
        self.container = mock.Mock(container_id='c1')

    def _post(self, url, **kwargs):
        kwargs = self.docker._set_request_timeout(kwargs)
        self.waited.append((url.rsplit('/', 1)[1], kwargs['timeout']))
        return mock.Mock(status_code=204)

    def test_a_start_is_waited_for(self):
        self.driver.start(None, self.container)

        self.assertEqual([('start', 170)], self.waited)

    def test_so_is_a_restart_and_its_grace_on_top(self):
        self.driver.reboot(None, self.container, 7)

        self.assertEqual([('restart', 177)], self.waited)

    def test_a_restart_that_holds_a_volume_ends_in_such_a_start(self):
        self.driver._holds_passthrough.return_value = True

        self.driver.reboot(None, self.container, 7)

        self.assertEqual([('start', 170)], self.waited)

    def test_what_comes_after_it_waits_as_before(self):
        self.driver.start(None, self.container)

        self.assertEqual(45, self.docker.timeout)

    def test_never_less_than_any_other_call(self):
        self.config(start_timeout=10, group='docker')

        self.driver.start(None, self.container)

        self.assertEqual([('start', 45)], self.waited)
