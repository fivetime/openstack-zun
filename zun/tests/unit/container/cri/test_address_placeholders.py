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

import shutil
import tempfile
from unittest import mock

from zun.common import exception
from zun.container.cri import driver as cri_driver
from zun.container.cri import placeholders
from zun.criapi import api_pb2
from zun.tests import base

IP = 'a' * 32
IPS = 'b' * 32
ADDRESSES = {
    'net-b': [{'addr': 'fd00::5', 'version': 6},
              {'addr': '10.0.1.5', 'version': 4}],
    'net-a': [{'addr': '', 'version': 4},
              {'addr': '10.0.0.5', 'version': 4}],
}


class TestWhatAPlaceholderStandsFor(base.BaseTestCase):
    """The addresses a pod is said to have, as who made it reads them.

    The networks by name, the first address of each family, IPv4 first:
    what the caller writes in the pod's status has to be what its
    containers were started with.
    """

    def test_the_first_of_each_family_ipv4_first(self):
        self.assertEqual(['10.0.0.5', 'fd00::5'],
                         placeholders.pod_addresses(ADDRESSES))

    def test_one_stands_for_the_first_and_one_for_all(self):
        self.assertEqual(
            {IP: '10.0.0.5', IPS: '10.0.0.5,fd00::5'},
            placeholders.values({IP: 'podIP', IPS: 'podIPs'}, ADDRESSES))

    def test_a_capsule_without_an_address_is_not_started_with_the_marks(
            self):
        self.assertRaises(exception.ZunException, placeholders.values,
                          {IP: 'podIP'}, {})

    def test_every_occurrence_in_a_text_is_filled(self):
        said = placeholders.values({IP: 'podIP'}, ADDRESSES)
        self.assertEqual('--a=10.0.0.5 --b=10.0.0.5',
                         placeholders.fill('--a=%s --b=%s' % (IP, IP), said))
        self.assertEqual('untouched', placeholders.fill('untouched', said))


class TestAMemberIsStartedWithTheAddresses(base.TestCase):
    """What the runtime is sent has the addresses, the record the marks."""

    def _config(self, capsule_marks, **member):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        cri_driver.CONF.set_override('cri_hosts_root', root)
        drv = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        capsule = mock.Mock(uuid='c-1', hostname=None, addresses=ADDRESSES,
                            address_placeholders=capsule_marks)
        given = dict(
            uuid='m-1', image='alpine', command=None, environment=None,
            workdir=None, labels=None, entrypoint=None, tty=False,
            interactive=False, cpu=None, memory=None, swap=None,
            restart_policy={}, annotations=None, healthcheck=None)
        given.update(member)
        container = mock.Mock(**given)
        container.name = 'main'
        self.container = container
        with mock.patch.object(drv, '_probe_helper_mount',
                               return_value=None), \
                mock.patch.object(drv, '_snapshot_annotations',
                                  return_value={}), \
                mock.patch.object(cri_driver, '_asked', return_value=None), \
                mock.patch.object(
                    cri_driver, '_linux_security_context',
                    return_value=api_pb2.LinuxContainerSecurityContext()):
            return drv._get_container_config(None, capsule, container, {})

    def test_environment_command_and_arguments_are_filled(self):
        config = self._config(
            {IP: 'podIP', IPS: 'podIPs'},
            environment={'POD_IP': IP, 'ALL': 'x=' + IPS, 'PLAIN': 'p'},
            entrypoint=['serve', '--bind=' + IP],
            command=['--advertise=%s:80' % IP, '--peers', IPS])
        self.assertEqual(
            {'POD_IP': b'10.0.0.5', 'ALL': b'x=10.0.0.5,fd00::5',
             'PLAIN': b'p'},
            {e.key: e.value for e in config.envs})
        self.assertEqual(['serve', '--bind=10.0.0.5'], list(config.command))
        self.assertEqual(['--advertise=10.0.0.5:80', '--peers',
                          '10.0.0.5,fd00::5'], list(config.args))
        # The record keeps the marks: a member made again is filled again,
        # with what the capsule's addresses are then.
        self.assertEqual({'POD_IP': IP, 'ALL': 'x=' + IPS, 'PLAIN': 'p'},
                         self.container.environment)
        self.assertEqual(['serve', '--bind=' + IP],
                         self.container.entrypoint)

    def test_a_capsule_without_marks_is_sent_what_it_gave(self):
        config = self._config(None, environment={'POD_IP': IP},
                              command=[IP])
        self.assertEqual([b'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'],
                         [e.value for e in config.envs])
        self.assertEqual([IP], list(config.args))
