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

"""Who starts a host's containers again when the host is back.

dockerd does, by their restart policies, the moment it is up: before
this service has looked at the records, so also those that were moved to
another host while this one was dark. Started with --restart=false it
starts none, and this service starts them, after it has removed what the
records no longer put here.
"""

from unittest import mock

from zun.common import consts
from zun.compute import manager
import zun.conf
from zun.container.docker import driver as docker_driver
from zun.tests import base

CONF = zun.conf.CONF


def _container(policy, status, task_state=None):
    return mock.Mock(
        uuid='u', status=status, task_state=task_state,
        restart_policy=(
            {'Name': policy, 'MaximumRetryCount': '0'} if policy else None))


class TestWhatTheDaemonWouldHaveStarted(base.TestCase):

    # policy, recorded, found, started
    CASES = (
        ('always', consts.RUNNING, consts.STOPPED, True),
        ('unless-stopped', consts.RUNNING, consts.STOPPED, True),
        # The host went dark under it: that is a failure, not its own end.
        ('on-failure', consts.RUNNING, consts.STOPPED, True),
        # dockerd starts these whatever they were.
        ('always', consts.STOPPED, consts.STOPPED, True),
        # Stopped by their owner, and stay so.
        ('unless-stopped', consts.STOPPED, consts.STOPPED, False),
        ('on-failure', consts.STOPPED, consts.STOPPED, False),
        # dockerd would not have, and nothing here says the owner would.
        (None, consts.RUNNING, consts.STOPPED, False),
        ('no', consts.RUNNING, consts.STOPPED, False),
        # Up already: the daemon was not told to leave them.
        ('always', consts.RUNNING, consts.RUNNING, False),
        # Never made, or not known to the runtime.
        ('always', consts.CREATED, consts.CREATED, False),
        ('always', consts.ERROR, consts.ERROR, False),
        ('always', consts.RUNNING, consts.ERROR, False),
    )

    def test_by_its_policy_and_what_it_was(self):
        for policy, recorded, found, started in self.CASES:
            with self.subTest(policy=policy, recorded=recorded, found=found):
                self.assertEqual(
                    started,
                    manager.Manager._daemon_would_have_started(
                        _container(policy, recorded), recorded, found))

    def test_not_one_on_its_way_out(self):
        self.assertFalse(manager.Manager._daemon_would_have_started(
            _container('always', consts.RUNNING, consts.CONTAINER_DELETING),
            consts.RUNNING, consts.STOPPED))


class TestTheServiceStartsThem(base.TestCase):

    def _manager(self, found):
        with mock.patch.object(manager.Manager, '__init__',
                               return_value=None):
            m = manager.Manager()
        m.host = 'node-1'
        m.driver = mock.Mock(spec=docker_driver.DockerDriver)
        m.driver.list.return_value = (
            [mock.Mock(uuid='u', status=found)], [])
        m._backfill_mac_addresses = mock.Mock()
        m._resume_capsules = mock.Mock()
        m._remount_volume = mock.Mock()
        m._init_container = mock.Mock(return_value=False)
        m.container_start = mock.Mock()
        return m

    def _start(self, m, container):
        with mock.patch('zun.objects.Container.list_by_host',
                        return_value=[container]):
            m._init_containers(mock.sentinel.context)

    def test_asked_to_it_starts_what_the_daemon_left(self):
        CONF.set_override('start_containers_the_daemon_left', True,
                          group='compute')
        m = self._manager(consts.STOPPED)
        container = _container('always', consts.RUNNING)

        self._start(m, container)

        m.container_start.assert_called_once_with(
            mock.sentinel.context, container)

    def test_not_asked_to_it_leaves_them_to_the_daemon(self):
        m = self._manager(consts.STOPPED)

        self._start(m, _container('always', consts.RUNNING))

        m.container_start.assert_not_called()

    def test_an_operation_taken_up_again_decides_for_itself(self):
        CONF.set_override('start_containers_the_daemon_left', True,
                          group='compute')
        m = self._manager(consts.STOPPED)
        m._init_container.return_value = True

        self._start(m, _container('always', consts.RUNNING))

        m.container_start.assert_not_called()

    def test_what_it_was_is_read_before_anything_changes_it(self):
        CONF.set_override('start_containers_the_daemon_left', True,
                          group='compute')
        m = self._manager(consts.STOPPED)
        container = _container('unless-stopped', consts.RUNNING)

        def reconciled(context, c):
            c.status = consts.STOPPED
            return False
        m._init_container.side_effect = reconciled

        self._start(m, container)

        m.container_start.assert_called_once()

    def test_one_that_does_not_start_does_not_stop_the_rest(self):
        CONF.set_override('start_containers_the_daemon_left', True,
                          group='compute')
        m = self._manager(consts.STOPPED)
        m.container_start.side_effect = RuntimeError('no')

        self._start(m, _container('always', consts.RUNNING))
