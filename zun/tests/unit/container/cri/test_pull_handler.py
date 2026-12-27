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

"""A pull says which runtime the image is for.

A runtime can have a snapshotter of its own. An image pulled without the
runtime's name is unpacked into the default one and unpacked again as the
container is made, where containerd was measured to lose what a layer
deletes.
"""

from unittest import mock

import grpc

from zun.container.cri import driver as cri_driver
from zun.criapi import api_pb2
from zun.tests import base


class _RpcError(grpc.RpcError):
    pass


class PullHandlerTest(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.image_stub = mock.Mock()
        self.driver.runtime_stub = mock.Mock()
        self._reports('runc', 'kata-qemu')
        self.config(container_runtime='runc')

    def _reports(self, *names):
        self.driver.runtime_stub.Status.return_value = (
            api_pb2.StatusResponse(runtime_handlers=[
                api_pb2.RuntimeHandler(name=name) for name in names]))

    def _pulled_for(self, runtime=None):
        self.driver._pull_image_ref('nginx:1', None, runtime)
        request = self.driver.image_stub.PullImage.call_args[0][0]
        self.assertEqual('nginx:1', request.image.image)
        return request.image.runtime_handler

    def test_the_runtime_asked_for_is_named(self):
        self.assertEqual('kata-qemu', self._pulled_for('kata-qemu'))

    def test_the_configured_runtime_is_named_when_none_is_asked_for(self):
        self.assertEqual('runc', self._pulled_for())

    def test_a_runtime_the_node_does_not_report_is_not_named(self):
        # containerd refuses a pull that names a handler it does not have.
        self.assertEqual('', self._pulled_for('kata-clh'))

    def test_none_is_named_when_the_node_reports_no_handlers(self):
        self._reports()
        self.assertEqual('', self._pulled_for('kata-qemu'))

    def test_none_is_named_when_the_node_cannot_be_asked(self):
        self.driver.runtime_stub.Status.side_effect = _RpcError()
        self.assertEqual('', self._pulled_for('kata-qemu'))

    def test_none_is_named_with_no_runtime_at_all(self):
        self.config(container_runtime='')
        self.assertEqual('', self._pulled_for())

    def test_a_sandbox_config_goes_with_the_name(self):
        """containerd before 2026-11 reads the name only next to one.

        Without it the image went to the default snapshotter, and what a
        later layer deletes was back in the container.
        """
        self._pulled_for('kata-qemu')

        request = self.driver.image_stub.PullImage.call_args[0][0]
        self.assertTrue(request.HasField('sandbox_config'))
        # Nothing in it: a field that is set can change what is pulled.
        self.assertEqual(api_pb2.PodSandboxConfig(), request.sandbox_config)
