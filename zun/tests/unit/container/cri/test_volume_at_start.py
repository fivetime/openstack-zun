# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""A volume attached at the start reaches a container made before it.

A mount may ask to be attached when its container starts (API 1.72), so
that a container can be created while another still holds the volume. The
runtime fixes a container's mounts at the create, and the create asked for
the device of a volume that had no connection yet: every `docker run -v`
of a named volume failed on this driver. The container is made without
such a volume and made again with it as it starts.
"""

from unittest import mock

from zun.container.cri import driver as cri_driver
from zun.criapi import api_pb2
from zun.tests import base
from zun.volume import at_start


def _volmap(connection_info, path='/data'):
    return mock.Mock(volume_provider='cinder', contents=at_start.options(),
                     connection_info=connection_info, container_path=path)


class VolumeAtStartTest(base.TestCase):

    def setUp(self):
        super(VolumeAtStartTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        # Its sandbox runs: one that was put away is made again by the start.
        patcher = mock.patch.object(self.driver, '_sandbox_was_put_away',
                                    return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.container = mock.Mock(uuid='u-1', container_id='made-first',
                                   command=None, entrypoint=None, environment=None,
                                   runtime=None)
        patcher = mock.patch('zun.objects.VolumeMapping.list_by_container')
        self.volmaps = patcher.start()
        self.addCleanup(patcher.stop)

    def _status(self, state, paths=()):
        status = api_pb2.ContainerStatus(
            state=state,
            mounts=[api_pb2.Mount(container_path=p) for p in paths])
        self.driver.runtime_stub.ContainerStatus.return_value = mock.Mock(
            status=status)

    def test_create_leaves_out_a_volume_that_waits(self):
        waiting, attached = _volmap(None, '/late'), _volmap('{}', '/now')
        with mock.patch.object(self.driver, '_get_mounts',
                               return_value=[]) as mounts, \
                mock.patch.object(self.driver, '_probe_helper_mount',
                                  side_effect=RuntimeError('far enough')):
            self.assertRaises(
                RuntimeError, self.driver._get_container_config, {},
                self.container, self.container,
                {'u-1': [waiting, attached]})
        self.assertEqual([attached], mounts.call_args[0][1])

    def test_start_makes_it_again_with_the_volume(self):
        self.volmaps.return_value = [_volmap('{"data": {}}')]
        self._status(api_pb2.ContainerState.CONTAINER_CREATED)
        with mock.patch.object(self.driver,
                               '_create_again_with_volumes') as again:
            self.driver.start({}, self.container)
        again.assert_called_once_with({}, self.container)

    def test_start_leaves_alone_one_that_has_it(self):
        self.volmaps.return_value = [_volmap('{"data": {}}')]
        self._status(api_pb2.ContainerState.CONTAINER_CREATED, ['/data'])
        with mock.patch.object(self.driver,
                               '_create_again_with_volumes') as again:
            self.driver.start({}, self.container)
        again.assert_not_called()

    def test_start_leaves_alone_one_that_has_run(self):
        self.volmaps.return_value = [_volmap('{"data": {}}')]
        self._status(api_pb2.ContainerState.CONTAINER_EXITED)
        with mock.patch.object(self.driver,
                               '_create_again_with_volumes') as again:
            self.driver.start({}, self.container)
        again.assert_not_called()

    def test_made_again_before_the_first_is_removed(self):
        self.volmaps.return_value = [_volmap('{"data": {}}')]
        order = []

        def create(context, capsule, container, volumes, **kwargs):
            order.append(('create', container.container_id,
                          kwargs.get('attempt')))
            container.container_id = 'made-again'

        with mock.patch.object(self.driver, '_sandbox_of',
                               return_value='sandbox'), \
                mock.patch.object(self.driver, '_attempt_of',
                                  return_value=0), \
                mock.patch.object(self.driver, '_create_container',
                                  side_effect=create), \
                mock.patch.object(
                    self.driver, '_remove_container',
                    side_effect=lambda i: order.append(('remove', i))):
            self.driver._create_again_with_volumes({}, self.container)
        self.assertEqual([('create', 'sandbox', 1),
                          ('remove', 'made-first')], order)
        self.assertEqual('made-again', self.container.container_id)
