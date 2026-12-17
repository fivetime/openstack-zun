#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
#    implied. See the License for the specific language governing
#    permissions and limitations under the License.

"""A create that fails leaves nothing behind.

The sandbox and its Neutron port exist before the first member container
does. Nothing above the driver will ever remove them once the create has
failed: the manager unsets the host, and the API then deletes the capsule by
dropping its rows without telling any compute node. Measured on the testbed:
9 sandboxes running for three weeks, each holding a port and an address,
none of them known to the database.
"""

import os
import tempfile
from unittest import mock

from zun.container.cri import driver as cri_driver
from zun.tests import base


class CreateCleanupTest(base.TestCase):

    def setUp(self):
        super(CreateCleanupTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.context = mock.Mock()
        self.member = mock.Mock(uuid='m-1')
        self.capsule = mock.Mock(uuid='c-1', container_id=None,
                                 addresses=None, containers=[self.member],
                                 init_containers=[])

        def sandbox_up(context, capsule, requested_networks, labels=None):
            capsule.addresses = {'net-1': [{'port': 'p-1',
                                            'preserve_on_delete': False}]}
            capsule.container_id = 'sb-1'

        self.create_sandbox = self._patch('_create_pod_sandbox',
                                          side_effect=sandbox_up)
        self.create_container = self._patch('_create_container')
        self._patch('_record_start')
        self.delete_sandbox = self._patch('_delete_sandbox')
        self.delete_ports = self._patch('_delete_neutron_ports')

    def _patch(self, name, **kwargs):
        patcher = mock.patch.object(cri_driver.CriDriver, name, **kwargs)
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def _create(self):
        return self.driver.create_capsule(self.context, self.capsule, {},
                                          [{'network': 'net-1'}], {})

    def test_a_member_that_fails_takes_the_sandbox_and_port_with_it(self):
        self.create_container.side_effect = RuntimeError('no such image')

        self.assertRaisesRegex(RuntimeError, 'no such image', self._create)

        self.delete_sandbox.assert_called_once_with(self.context, self.capsule,
                                                    'sb-1')
        self.delete_ports.assert_called_once_with(self.context, self.capsule)
        # The row about to be saved as ERROR names nothing that is gone.
        self.assertIsNone(self.capsule.container_id)
        self.assertEqual({}, self.capsule.addresses)

    def test_a_sandbox_that_never_came_up_still_releases_its_port(self):
        def port_then_boom(context, capsule, requested_networks, labels=None):
            capsule.addresses = {'net-1': [{'port': 'p-1',
                                            'preserve_on_delete': False}]}
            raise RuntimeError('RunPodSandbox: no space left')

        self.create_sandbox.side_effect = port_then_boom

        self.assertRaisesRegex(RuntimeError, 'no space left', self._create)

        # No sandbox id, so nothing to remove -- and no removal attempted,
        # since one would fail and drown the real error.
        self.delete_sandbox.assert_not_called()
        self.delete_ports.assert_called_once_with(self.context, self.capsule)

    def test_a_failing_cleanup_neither_hides_the_error_nor_stops(self):
        self.create_container.side_effect = RuntimeError('no such image')
        self.delete_sandbox.side_effect = RuntimeError('shim is gone')

        # The tenant reads the create's error, not the cleanup's.
        self.assertRaisesRegex(RuntimeError, 'no such image', self._create)

        # The port is released even though the sandbox would not go, and the
        # row keeps naming the sandbox that is still there.
        self.delete_ports.assert_called_once_with(self.context, self.capsule)
        self.assertEqual('sb-1', self.capsule.container_id)
        self.assertEqual({}, self.capsule.addresses)

    def test_a_create_that_succeeds_removes_nothing(self):
        self._create()

        self.delete_sandbox.assert_not_called()
        self.delete_ports.assert_not_called()
        self.assertEqual('sb-1', self.capsule.container_id)


class ContainerCreateCleanupTest(CreateCleanupTest):
    """The same for a container of the Container API, in a sandbox of its own.

    Measured on the testbed (2026-12-17): three creates whose image was
    refused left three Neutron ports behind. The orphan sweep took the
    sandboxes 14 minutes later, but not the ports.
    """

    def setUp(self):
        super().setUp()
        self.capsule = mock.Mock(uuid='c-1', container_id=None,
                                 addresses=None)
        self._patch('_sandbox_of', return_value='sb-1')
        patcher = mock.patch.object(cri_driver,
                                    '_refuse_what_cri_cannot_carry')
        patcher.start()
        self.addCleanup(patcher.stop)

    def _create(self):
        return self.driver.create(self.context, self.capsule, {},
                                  [{'network': 'net-1'}], {})

    def test_a_container_made_before_it_failed_is_found_by_its_sandbox(self):
        def made_then_boom(context, sandbox, container, volumes, start):
            container.container_id = 'ctr-1'
            raise RuntimeError('cannot mount')

        self.create_container.side_effect = made_then_boom

        self.assertRaisesRegex(RuntimeError, 'cannot mount', self._create)

        self.delete_sandbox.assert_called_once_with(self.context, self.capsule,
                                                    'sb-1')
        self.delete_ports.assert_called_once_with(self.context, self.capsule)


class PodCgroupOfASandboxThatNeverCameUpTest(base.TestCase):
    """The capsule's cgroup goes even when its sandbox never existed.

    The directory is made before RunPodSandbox (the ceiling is written into
    it first), and the runtime makes it too. Only the sandbox removal used to
    remove it, and with no sandbox id there is no sandbox removal: measured on
    the testbed, 24 empty directories under zun.slice on one node, every one
    a capsule whose sandbox failed to start.
    """

    def setUp(self):
        super(PodCgroupOfASandboxThatNeverCameUpTest, self).setUp()
        self.config(cri_cgroup_driver='cgroupfs')
        self.root = tempfile.mkdtemp()
        p = mock.patch.object(cri_driver.CriDriver, 'CGROUP_ROOT', self.root)
        p.start()
        self.addCleanup(p.stop)
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.context = mock.Mock()
        self.capsule = mock.Mock(uuid='c-1', container_id=None,
                                 addresses=None, containers=[],
                                 init_containers=[], runtime='kata-qemu')
        self.pod_dir = os.path.join(
            self.root,
            self.driver._sandbox_cgroup_parent(self.capsule).lstrip('/'))
        os.makedirs(self.pod_dir)
        for name in ('_delete_neutron_ports', '_release_shares',
                     '_remove_files_of'):
            p = mock.patch.object(cri_driver.CriDriver, name)
            p.start()
            self.addCleanup(p.stop)

    def test_a_failed_create_removes_the_cgroup(self):
        self.driver._undo_create(self.context, self.capsule)
        self.assertFalse(os.path.exists(self.pod_dir))

    def test_deleting_a_capsule_without_a_sandbox_removes_the_cgroup(self):
        # Those already left behind by a create that failed before this.
        self.driver.delete_capsule(self.context, self.capsule, False)
        self.assertFalse(os.path.exists(self.pod_dir))

    def test_a_cgroup_still_in_use_is_left_and_is_no_error(self):
        os.makedirs(os.path.join(self.pod_dir, 'still-running'))
        self.driver._undo_create(self.context, self.capsule)
        self.driver.delete_capsule(self.context, self.capsule, False)
        self.assertTrue(os.path.exists(self.pod_dir))

    def test_a_systemd_slice_is_released_the_same_way(self):
        self.config(cri_cgroup_driver='systemd')
        with mock.patch.object(cri_driver.CriDriver,
                               '_release_slice') as release:
            self.driver._undo_create(self.context, self.capsule)
        release.assert_called_once_with(self.capsule)


class OwnerLabelTest(base.TestCase):
    """Every sandbox this driver makes says whose it is.

    The orphan sweep reaps only sandboxes carrying the owner label whose row
    is gone, and leaves an unlabelled one alone as the kubelet's. A capsule's
    sandbox used to carry no label, so the sweep could never have reached the
    ones this driver leaked, whatever it was set to.
    """

    def setUp(self):
        super(OwnerLabelTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.driver.runtime_stub.RunPodSandbox.return_value = mock.Mock(
            pod_sandbox_id='sb-1')
        self.capsule = mock.Mock(uuid='c-1', runtime='runc', dns=None,
                                 dns_search=None, annotations={})
        for name in ('_write_cni_metadata', '_apply_pod_ceiling',
                     '_apply_host_io_limits'):
            p = mock.patch.object(cri_driver.CriDriver, name)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(cri_driver.CriDriver, '_get_sandbox_config')
        self.sandbox_config = p.start()
        self.addCleanup(p.stop)
        # A real message: the request the sandbox goes into is protobuf, and
        # protobuf will not take a mock for a field.
        self.sandbox_config.return_value = cri_driver.api_pb2.PodSandboxConfig()

    def _labels_sent(self):
        return self.sandbox_config.call_args.kwargs['labels']

    def test_a_capsule_sandbox_is_labelled_with_its_owner(self):
        self.driver._create_pod_sandbox(mock.Mock(), self.capsule, [])
        self.assertEqual({cri_driver.CriDriver.OWNER_LABEL: 'c-1'},
                         self._labels_sent())

    def test_labels_a_caller_asks_for_are_kept(self):
        self.driver._create_pod_sandbox(mock.Mock(), self.capsule, [],
                                        labels={'tier': 'gold'})
        self.assertEqual({cri_driver.CriDriver.OWNER_LABEL: 'c-1',
                          'tier': 'gold'}, self._labels_sent())
