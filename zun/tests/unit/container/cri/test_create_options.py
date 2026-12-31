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

"""The API 1.53 create options on the CRI driver: carried or refused."""

from unittest import mock

from zun.common import exception
from zun.compute import reasons
from zun.container.cri import driver as cri_driver
from zun.criapi import api_pb2
from zun.tests import base


def _container(**fields):
    defaults = dict(extra_hosts=None, ulimits=None, shm_size=None,
                    read_only=None, init=None, group_add=None,
                    oom_score_adj=None, tmpfs=None, dns_options=None,
                    user=None, privileged=False, healthcheck=None,
                    entrypoint=None, command=None)
    defaults.update(fields)
    return mock.Mock(**defaults)


class TestCarried(base.TestCase):

    def test_read_only_and_numeric_groups_reach_the_security_context(self):
        sc = cri_driver._linux_security_context(
            _container(read_only=True, group_add=['1001', '1002']))

        self.assertTrue(sc.readonly_rootfs)
        self.assertEqual([1001, 1002], list(sc.supplemental_groups))

    def test_fs_group_is_added_to_the_groups_asked_for(self):
        sc = cri_driver._linux_security_context(_container(
            group_add=['1001'],
            healthcheck={'k8s_security_context': {'fsGroup': 2000}}))

        self.assertEqual([1001, 2000], list(sc.supplemental_groups))

    def test_each_container_has_its_own_processes(self):
        # Left unset the CRI shares them: PID 1 is the sandbox's, and a
        # container that kills it takes the whole capsule down.
        sc = cri_driver._linux_security_context(_container())
        self.assertEqual(api_pb2.CONTAINER, sc.namespace_options.pid)
        self.assertEqual(api_pb2.POD, sc.namespace_options.network)
        self.assertEqual(api_pb2.POD, sc.namespace_options.ipc)

    def test_nothing_asked_sets_nothing(self):
        sc = cri_driver._linux_security_context(_container())

        self.assertFalse(sc.readonly_rootfs)
        self.assertEqual([], list(sc.supplemental_groups))

    def test_a_sandbox_is_never_left_to_name_itself(self):
        # Empty is not "generate one": the runtime writes the node's hostname.
        capsule = mock.Mock(uuid='8c65aabd-d9cc-4492-8cb0-050b3b391441',
                            hostname=None)
        self.assertEqual('8c65aabdd9cc',
                         cri_driver._sandbox_hostname(capsule))

    def test_a_sandbox_gets_the_hostname_asked_for(self):
        capsule = mock.Mock(uuid='c-1', hostname='web-0')
        self.assertEqual('web-0', cri_driver._sandbox_hostname(capsule))

    def test_dns_options_reach_the_sandbox(self):
        drv = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        capsule = mock.Mock(uuid='c-1', hostname=None)
        with mock.patch.object(drv, '_sandbox_cgroup_parent',
                               return_value=''), \
                mock.patch.object(drv, '_log_directory', return_value='/l'), \
                mock.patch.object(drv, '_member_resources',
                                  return_value=[]), \
                mock.patch.object(cri_driver.cri_resources,
                                  'sandbox_resources', return_value={}):
            config = drv._get_sandbox_config(
                capsule, ['10.0.0.2'], ['svc'], dns_options=['ndots:2'])

        self.assertEqual(['ndots:2'], list(config.dns_config.options))


class TestWhatRuns(base.TestCase):

    def _runs(self, entrypoint, command):
        return cri_driver._what_runs(
            _container(entrypoint=entrypoint, command=command))

    def test_the_images_own_entrypoint_unless_one_is_given(self):
        self.assertEqual(([], ['-v']), self._runs(None, ['-v']))
        self.assertEqual(([], []), self._runs([], None))
        self.assertEqual((['/bin/tini', '--'], ['sleep', '9']),
                         self._runs(['/bin/tini', '--'], ['sleep', '9']))

    def test_an_empty_entrypoint_takes_the_images_away(self):
        # `docker run --entrypoint '' image echo hi`. Passed on as it was,
        # the runtime looked for a program with no name.
        self.assertEqual((['echo', 'hi'], []), self._runs([''],
                                                          ['echo', 'hi']))

    def test_an_empty_entrypoint_and_no_command_leave_nothing_to_run(self):
        # And not the image's: docker answers this too, before anything is
        # made.
        error = self.assertRaises(
            exception.Invalid, cri_driver._refuse_what_cri_cannot_carry,
            _container(entrypoint=[''], command=[]))
        self.assertEqual(reasons.NO_COMMAND, str(error))


class TestRefused(base.TestCase):

    def test_each_option_without_a_cri_field_is_refused_by_name(self):
        for field, value in (('ulimits', [{'name': 'nofile', 'soft': 1,
                                           'hard': 2}]),
                             ('shm_size', 64),
                             ('init', True),
                             ('tmpfs', {'/run': ''})):
            error = self.assertRaises(
                exception.Invalid, cri_driver._refuse_what_cri_cannot_carry,
                _container(**{field: value}))
            self.assertIn(field, str(error))

    def test_extra_hosts_are_not_refused(self):
        # They are written into the hosts file made for the sandbox.
        cri_driver._refuse_what_cri_cannot_carry(
            _container(extra_hosts=['db:10.0.0.5']))

    def test_a_named_group_is_for_the_image_to_number(self):
        # test_groups_by_name: it is looked up as the container is made.
        cri_driver._refuse_what_cri_cannot_carry(
            _container(group_add=['audio']))
        sc = cri_driver._linux_security_context(
            _container(group_add=['audio', '7']))
        self.assertEqual([7], list(sc.supplemental_groups))

    def test_init_false_and_what_it_can_carry_pass(self):
        cri_driver._refuse_what_cri_cannot_carry(_container(
            init=False, read_only=True, group_add=['1'], oom_score_adj=5,
            dns_options=['ndots:2']))

    def test_the_refusal_comes_before_any_sandbox(self):
        drv = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        with mock.patch.object(drv, '_create_pod_sandbox') as sandbox:
            self.assertRaises(exception.Invalid, drv.create, mock.Mock(),
                              _container(shm_size=64, uuid='c-1'), {}, [],
                              {})
        sandbox.assert_not_called()
