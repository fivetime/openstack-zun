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

from collections import defaultdict
import os
import socket
from unittest import mock

import fixtures

from docker import errors
from oslo_utils import units
from oslo_utils import uuidutils

from zun.common import consts
from zun.common import exception
from zun import conf
from zun.container.docker import driver as docker_driver
from zun.container.docker.driver import DockerDriver
from zun.container.docker import utils as docker_utils
from zun.objects.container import Capsule
from zun.objects.container import Container
from zun.tests.unit.container import base
from zun.tests.unit.db import utils
from zun.tests.unit.objects import utils as obj_utils

LSCPU_ON = """# The following is the parsable format, which can be fed to other
# programs. Each different item in every column has an unique ID
# starting from zero.
# Socket,CPU,Online
0,0,Y
0,8,Y"""

CONF = conf.CONF

_numa_node = {
    'id': 0,
    'cpuset': [8],
    'mem_available': 32768,
    'mem_total': 32768,
    'pinned_cpus': []
}

_numa_topo_spec = [_numa_node]


class TestDockerDriver(base.DriverTestCase):

    @mock.patch('zun.container.docker.driver.DockerDriver.'
                '_get_host_storage_info')
    def setUp(self, mock_get):
        super(TestDockerDriver, self).setUp()
        self.driver = DockerDriver()
        dfc_patcher = mock.patch.object(docker_utils, 'docker_client')
        docker_client = dfc_patcher.start()
        self.dfc_context_manager = docker_client.return_value
        self.mock_docker = mock.MagicMock()
        self.mock_default_container = obj_utils.get_test_container(
            self.context)
        self.dfc_context_manager.__enter__.return_value = self.mock_docker
        self.addCleanup(dfc_patcher.stop)

    def test_get_logs_url(self):
        CONF.set_override('docker_remote_api_host', '10.0.0.7', 'docker')
        CONF.set_override('docker_remote_api_port', '2375', 'docker')
        CONF.set_override('docker_remote_api_version', '1.44', 'docker')
        container = self.mock_default_container
        container.container_id = 'abc123'

        url = self.driver.get_logs_url(self.context, container)

        self.assertEqual(
            'ws://10.0.0.7:2375/v1.44/containers/abc123'
            '/attach/ws?logs=0&stream=1&stdin=0&stdout=1&stderr=1', url)

    def test_get_logs_url_carries_only_what_was_asked_for(self):
        CONF.set_override('docker_remote_api_host', '10.0.0.7', 'docker')
        CONF.set_override('docker_remote_api_port', '2375', 'docker')
        CONF.set_override('docker_remote_api_version', '1.44', 'docker')
        container = self.mock_default_container
        container.container_id = 'abc123'

        url = self.driver.get_logs_url(self.context, container,
                                       stdout=False, stderr=True)

        self.assertIn('stdout=0&stderr=1', url)

    def test_get_logs_url_never_opens_stdin(self):
        """Following output must not become a way to type at the process.

        It is also what lets a container made without a terminal be
        followed at all -- the daemon refuses a session asking for a stdin
        that container has not got.
        """
        CONF.set_override('docker_remote_api_host', '10.0.0.7', 'docker')
        container = self.mock_default_container
        container.container_id = 'abc123'

        self.assertIn('stdin=0',
                      self.driver.get_logs_url(self.context, container))

    def test_inspect_image_path_is_none(self):
        self.mock_docker.inspect_image = mock.Mock()
        mock_image = mock.MagicMock()
        self.driver.inspect_image(mock_image)
        self.mock_docker.inspect_image.assert_called_once_with(mock_image)

    def test_get_image(self):
        self.mock_docker.get_image = mock.Mock()
        self.driver.get_image(name='image_name')
        self.mock_docker.get_image.assert_called_once_with('image_name')

    @mock.patch('zun.image.glance.driver.GlanceDriver.delete_image_tar')
    def test_delete_image(self, mock_delete_image):
        self.mock_docker.inspect_image = mock.Mock(
            return_value={'RepoTags': ['ubuntu:1']})
        img_id = '1234'
        self.driver.delete_image(self.context, img_id, 'glance')
        self.mock_docker.inspect_image.assert_called_once_with(img_id)
        self.assertTrue(mock_delete_image.called)

    def _removed(self, tags, digests):
        self.mock_docker.inspect_image = mock.Mock(
            return_value={'RepoTags': tags, 'RepoDigests': digests})
        names = set(tags) | {d for d in digests
                             if not any(d.split('@')[0] == t.split(':')[0]
                                        for t in tags)}

        def remove(name):
            if name == 'sha256:1':
                if names:
                    raise errors.APIError('must be forced')
            elif name in names:
                names.remove(name)
                return
            raise errors.NotFound('no such image')

        self.mock_docker.remove_image = mock.Mock(side_effect=remove)
        self.driver.remove_local_image('sha256:1')
        return names

    def test_an_image_two_tenants_pulled_is_removed(self):
        self.assertEqual(set(), self._removed(
            [], ['h/cache-a/x@sha256:2', 'h/cache-b/x@sha256:2']))
        self.assertEqual(set(), self._removed(
            ['x:1', 'x:2', 'y:1'], ['x@sha256:2']))

    def test_an_image_without_a_name_is_removed(self):
        self.mock_docker.inspect_image = mock.Mock(
            return_value={'RepoTags': [], 'RepoDigests': None})
        self.mock_docker.remove_image = mock.Mock()
        self.driver.remove_local_image('sha256:1')
        self.mock_docker.remove_image.assert_called_once_with('sha256:1')

    def test_load_image(self):
        self.mock_docker.load_image = mock.Mock()
        mock_open_file = mock.mock_open()
        with mock.patch('zun.container.docker.driver.open', mock_open_file):
            self.driver.load_image('test')
            self.mock_docker.load_image.assert_called_once_with(
                mock_open_file.return_value)

    def test_images(self):
        self.mock_docker.images = mock.Mock()
        self.driver.images(repo='test')
        self.mock_docker.images.assert_called_once_with('test', False)

    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.connect_container_to_network')
    @mock.patch('zun.network.neutron.NeutronAPI.create_or_update_port')
    @mock.patch('zun.common.utils.get_security_group_ids')
    @mock.patch('zun.objects.container.Container.save')
    def test_create_image_path_is_none_with_overlay2(
            self, mock_save,
            mock_get_security_group_ids,
            mock_create_or_update_port,
            mock_connect):
        self.mock_docker.create_host_config = mock.Mock(
            return_value={'Id1': 'val1', 'key2': 'val2'})
        self.mock_docker.create_container = mock.Mock(
            return_value={'Id': 'val1', 'key1': 'val2'})
        self.mock_docker.create_networking_config = mock.Mock(
            return_value={'Id': 'val1', 'key1': 'val2'})
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': 'created',
                          'Config': {'Cmd': ['fake_command']}})
        image = {'path': '', 'image': '', 'repo': 'test', 'tag': 'test'}
        mock_container = self.mock_default_container
        mock_container.status = 'Creating'
        mock_container.healthcheck = {}
        networks = [{'network': 'fake-network'}]
        volumes = {}
        fake_port = {'mac_address': 'fake_mac'}
        mock_create_or_update_port.return_value = ([], fake_port)
        # DockerDriver with supported storage driver - overlay2
        self.driver._host.sp_disk_quota = True
        self.driver._host.storage_driver = 'overlay2'
        result_container = self.driver.create(self.context, mock_container,
                                              image, networks, volumes)
        host_config = {}
        host_config['mem_limit'] = '512M'
        host_config['cpu_shares'] = 1024
        host_config['cpu_quota'] = 100000
        host_config['cpu_period'] = 100000
        host_config['restart_policy'] = {'Name': 'no', 'MaximumRetryCount': 0}
        host_config['runtime'] = 'runc'
        host_config['binds'] = {}
        host_config['network_mode'] = 'fake-network'
        host_config['storage_opt'] = {'size': '20G'}
        host_config['privileged'] = False
        # The runtime is told memory-and-swap as one total, always. A swap of
        # 0 -- the default -- makes that total the memory itself, which is how
        # it is told there is no swap.
        host_config['memswap_limit'] = '512M'
        self.mock_docker.create_host_config.assert_called_once_with(
            **host_config)

        kwargs = {
            'name': '%sea8e2a25-2901-438d-8157-de7ffd68d051' %
                    consts.NAME_PREFIX,
            'command': ['fake_command'],
            'entrypoint': ['fake_entrypoint'],
            'environment': {'key1': 'val1', 'key2': 'val2'},
            'working_dir': '/home/ubuntu',
            'labels': {'key1': 'val1', 'key2': 'val2'},
            'host_config': {'Id1': 'val1', 'key2': 'val2'},
            'stdin_open': True,
            'tty': True,
            'hostname': 'testhost',
            'networking_config': {'Id': 'val1', 'key1': 'val2'},
            'mac_address': 'fake_mac',
            'ports': [('80', 'tcp')],
        }
        self.mock_docker.create_container.assert_called_once_with(
            image['repo'] + ":" + image['tag'], **kwargs)
        self.assertEqual('val1', result_container.container_id)
        self.assertEqual(result_container.status,
                         consts.CREATED)

    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.connect_container_to_network')
    @mock.patch('zun.network.neutron.NeutronAPI.create_or_update_port')
    @mock.patch('zun.common.utils.get_security_group_ids')
    @mock.patch('zun.objects.container.ContainerBase.save')
    def test_create_capsule_sets_ipc_mode_shareable(
            self, mock_save,
            mock_get_security_group_ids,
            mock_create_or_update_port,
            mock_connect):
        self.mock_docker.create_host_config = mock.Mock(
            return_value={'Id1': 'val1', 'key2': 'val2'})
        self.mock_docker.create_container = mock.Mock(
            return_value={'Id': 'val1', 'key1': 'val2'})
        self.mock_docker.create_networking_config = mock.Mock(
            return_value={'Id': 'val1', 'key1': 'val2'})
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': 'created',
                          'Config': {'Cmd': ['fake_command']}})
        image = {'path': '', 'image': '', 'repo': 'test', 'tag': 'test'}
        db_container = utils.get_test_container(
            container_type=consts.TYPE_CAPSULE,
            healthcheck={},
            exposed_ports={"80/tcp": {}},
        )
        mock_capsule = Capsule(self.context)
        for key in db_container:
            setattr(mock_capsule, key, db_container[key])
        mock_capsule.containers = []
        mock_capsule.init_containers = []
        mock_capsule.status = 'Creating'
        networks = [{'network': 'fake-network'}]
        volumes = {}
        fake_port = {'mac_address': 'fake_mac'}
        mock_create_or_update_port.return_value = ([], fake_port)
        self.driver._host.sp_disk_quota = True
        self.driver._host.storage_driver = 'overlay2'
        result_container = self.driver.create(self.context, mock_capsule,
                                              image, networks, volumes)
        host_config_call = self.mock_docker.create_host_config.call_args
        self.assertEqual('shareable', host_config_call[1].get('ipc_mode'))
        self.assertEqual('val1', result_container.container_id)

    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.connect_container_to_network')
    @mock.patch('zun.network.neutron.NeutronAPI.create_or_update_port')
    @mock.patch('zun.common.utils.get_security_group_ids')
    @mock.patch('zun.objects.container.Container.save')
    def test_create_image_path_is_none_with_devicemapper(
            self, mock_save,
            mock_get_security_group_ids,
            mock_create_or_update_port,
            mock_connect):
        self.mock_docker.create_host_config = mock.Mock(
            return_value={'Id1': 'val1', 'key2': 'val2'})
        self.mock_docker.create_container = mock.Mock(
            return_value={'Id': 'val1', 'key1': 'val2'})
        self.mock_docker.create_networking_config = mock.Mock(
            return_value={'Id': 'val1', 'key1': 'val2'})
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': 'created',
                          'Config': {'Cmd': ['fake_command']}})
        image = {'path': '', 'image': '', 'repo': 'test', 'tag': 'test'}
        mock_container = self.mock_default_container
        mock_container.status = 'Creating'
        mock_container.healthcheck = {}
        networks = [{'network': 'fake-network'}]
        volumes = {}
        fake_port = {'mac_address': 'fake_mac'}
        mock_create_or_update_port.return_value = ([], fake_port)
        # DockerDriver with supported storage driver - overlay2
        self.driver._host.sp_disk_quota = True
        self.driver._host.storage_driver = 'devicemapper'
        self.driver._host.default_base_size = 10
        result_container = self.driver.create(self.context, mock_container,
                                              image, networks, volumes)
        host_config = {}
        host_config['mem_limit'] = '512M'
        host_config['cpu_shares'] = 1024
        host_config['cpu_quota'] = 100000
        host_config['cpu_period'] = 100000
        host_config['restart_policy'] = {'Name': 'no', 'MaximumRetryCount': 0}
        host_config['runtime'] = 'runc'
        host_config['binds'] = {}
        host_config['network_mode'] = 'fake-network'
        host_config['storage_opt'] = {'size': '20G'}
        host_config['privileged'] = False
        # The runtime is told memory-and-swap as one total, always. A swap of
        # 0 -- the default -- makes that total the memory itself, which is how
        # it is told there is no swap.
        host_config['memswap_limit'] = '512M'
        self.mock_docker.create_host_config.assert_called_once_with(
            **host_config)

        kwargs = {
            'name': '%sea8e2a25-2901-438d-8157-de7ffd68d051' %
                    consts.NAME_PREFIX,
            'command': ['fake_command'],
            'entrypoint': ['fake_entrypoint'],
            'environment': {'key1': 'val1', 'key2': 'val2'},
            'working_dir': '/home/ubuntu',
            'labels': {'key1': 'val1', 'key2': 'val2'},
            'host_config': {'Id1': 'val1', 'key2': 'val2'},
            'stdin_open': True,
            'tty': True,
            'hostname': 'testhost',
            'networking_config': {'Id': 'val1', 'key1': 'val2'},
            'mac_address': 'fake_mac',
            'ports': [('80', 'tcp')],
        }
        self.mock_docker.create_container.assert_called_once_with(
            image['repo'] + ":" + image['tag'], **kwargs)
        self.assertEqual('val1', result_container.container_id)
        self.assertEqual(result_container.status,
                         consts.CREATED)

    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.connect_container_to_network')
    @mock.patch('zun.network.neutron.NeutronAPI.create_or_update_port')
    @mock.patch('zun.common.utils.get_security_group_ids')
    @mock.patch('zun.objects.container.Container.save')
    def test_create_docker_api_version_1_24(
            self, mock_save,
            mock_get_security_group_ids,
            mock_create_or_update_port,
            mock_connect):
        CONF.set_override("docker_remote_api_version", "1.24", "docker")
        self.mock_docker.create_host_config = mock.Mock(
            return_value={'Id1': 'val1', 'key2': 'val2'})
        self.mock_docker.create_container = mock.Mock(
            return_value={'Id': 'val1', 'key1': 'val2'})
        self.mock_docker.create_networking_config = mock.Mock(
            return_value={'Id': 'val1', 'key1': 'val2'})
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': 'created',
                          'Config': {'Cmd': ['fake_command']}})
        image = {'path': '', 'image': '', 'repo': 'test', 'tag': 'test'}
        mock_container = self.mock_default_container
        mock_container.status = 'Creating'
        mock_container.healthcheck = {}
        mock_container.runtime = None
        networks = [{'network': 'fake-network'}]
        volumes = {}
        fake_port = {'mac_address': 'fake_mac'}
        mock_create_or_update_port.return_value = ([], fake_port)
        result_container = self.driver.create(self.context, mock_container,
                                              image, networks, volumes)
        host_config = {}
        host_config['mem_limit'] = '512M'
        host_config['cpu_shares'] = 1024
        host_config['cpu_quota'] = 100000
        host_config['cpu_period'] = 100000
        host_config['restart_policy'] = {'Name': 'no', 'MaximumRetryCount': 0}
        host_config['runtime'] = None
        host_config['binds'] = {}
        host_config['network_mode'] = 'fake-network'
        host_config['storage_opt'] = {'size': '20G'}
        host_config['privileged'] = False
        # The runtime is told memory-and-swap as one total, always. A swap of
        # 0 -- the default -- makes that total the memory itself, which is how
        # it is told there is no swap.
        host_config['memswap_limit'] = '512M'
        self.mock_docker.create_host_config.assert_called_once_with(
            **host_config)

        kwargs = {
            'name': '%sea8e2a25-2901-438d-8157-de7ffd68d051' %
                    consts.NAME_PREFIX,
            'command': ['fake_command'],
            'entrypoint': ['fake_entrypoint'],
            'environment': {'key1': 'val1', 'key2': 'val2'},
            'working_dir': '/home/ubuntu',
            'labels': {'key1': 'val1', 'key2': 'val2'},
            'host_config': {'Id1': 'val1', 'key2': 'val2'},
            'stdin_open': True,
            'tty': True,
            'hostname': 'testhost',
            'networking_config': {'Id': 'val1', 'key1': 'val2'},
            'mac_address': 'fake_mac',
            'ports': [('80', 'tcp')],
        }
        self.mock_docker.create_container.assert_called_once_with(
            image['repo'] + ":" + image['tag'], **kwargs)
        self.assertEqual('val1', result_container.container_id)
        self.assertEqual(result_container.status,
                         consts.CREATED)

    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.connect_container_to_network')
    @mock.patch('zun.network.neutron.NeutronAPI.create_or_update_port')
    @mock.patch('zun.common.utils.get_security_group_ids')
    @mock.patch('zun.objects.container.Container.save')
    def test_create_docker_api_version_1_24_runtime_not_supported(
            self, mock_save,
            mock_get_security_group_ids,
            mock_create_or_update_port,
            mock_connect):
        CONF.set_override("docker_remote_api_version", "1.24", "docker")
        self.mock_docker.create_host_config = mock.Mock(
            return_value={'Id1': 'val1', 'key2': 'val2'})
        self.mock_docker.create_container = mock.Mock(
            return_value={'Id': 'val1', 'key1': 'val2'})
        self.mock_docker.create_networking_config = mock.Mock(
            return_value={'Id': 'val1', 'key1': 'val2'})
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': 'created',
                          'Config': {'Cmd': ['fake_command']}})
        image = {'path': '', 'image': '', 'repo': 'test', 'tag': 'test'}
        mock_container = self.mock_default_container
        mock_container.status = 'Creating'
        mock_container.runtime = 'runc'
        networks = [{'network': 'fake-network'}]
        volumes = {}
        fake_port = {'mac_address': 'fake_mac'}
        mock_create_or_update_port.return_value = ([], fake_port)
        with self.assertRaisesRegex(
                exception.ZunException,
                "Specifying runtime in Docker API is not supported"):
            self.driver.create(self.context, mock_container,
                               image, networks, volumes)

        self.mock_docker.create_host_config.assert_not_called()
        self.mock_docker.create_container.assert_not_called()

    @mock.patch('zun.container.docker.driver.DockerDriver'
                '._cleanup_network_for_container')
    def test_delete_success(self, mock_cleanup_network_for_container):
        self.mock_docker.remove_container = mock.Mock()
        mock_container = self.mock_default_container
        self.driver.delete(self.context, mock_container, True)
        self.assertTrue(mock_cleanup_network_for_container.called)
        self.mock_docker.remove_container.assert_called_once_with(
            mock_container.container_id, force=True)

    @mock.patch('zun.container.docker.driver.DockerDriver'
                '._cleanup_network_for_container')
    def test_delete_fail_no_result(self, mock_cleanup_network_for_container):
        with mock.patch.object(errors.APIError, '__str__',
                               return_value='404 Client Error: Not Found') as mock_init:
            self.mock_docker.remove_container = mock.Mock(
                side_effect=errors.APIError('Error', '', ''))
            mock_container = mock.MagicMock()
            self.driver.delete(self.context, mock_container, True)
            self.assertTrue(mock_cleanup_network_for_container.called)
            self.mock_docker.remove_container.assert_called_once_with(
                mock_container.container_id, force=True)
            self.assertEqual(1, mock_init.call_count)

    @mock.patch('zun.container.docker.driver.DockerDriver'
                '._cleanup_network_for_container')
    def test_delete_fail_raise_error(self, mock_cleanup_network_for_container):
        with mock.patch.object(errors.APIError, '__str__',
                               return_value='test') as mock_init:
            self.mock_docker.remove_container = mock.Mock(
                side_effect=errors.APIError('Error', '', ''))
            mock_container = mock.MagicMock()
            self.assertRaises(errors.APIError, self.driver.delete,
                              self.context, mock_container,
                              True)
            self.assertTrue(mock_cleanup_network_for_container.called)
            self.mock_docker.remove_container.assert_called_once_with(
                mock_container.container_id, force=True)
            self.assertEqual(2, mock_init.call_count)

    @mock.patch('zun.container.docker.driver.DockerDriver'
                '._holds_passthrough', return_value=False)
    @mock.patch('zun.container.docker.driver.zun_network.driver')
    def test_delete_goes_on_past_a_network_not_connected(self, mock_net,
                                                         mock_holds):
        # A container whose start failed to join its network (or whose
        # earlier delete got as far as disconnecting it) is not connected:
        # dockerd answers 500 "is not connected". That is no reason to
        # leave the container itself behind, nor the next network.
        not_connected = errors.APIError(
            '500 Server Error: Internal Server Error ("container c-1 is '
            'not connected to the network n-1")')
        driver = mock_net.return_value
        driver.disconnect_container_from_network.side_effect = [
            not_connected, None]
        self.mock_docker.remove_container = mock.Mock()
        mock_container = self.mock_default_container
        mock_container.addresses = {'net-1': [], 'net-2': []}

        with mock.patch.object(self.driver,
                               '_release_networks_left_unused'):
            self.driver.delete(self.context, mock_container, True)

        self.assertEqual(
            2, driver.disconnect_container_from_network.call_count)
        self.mock_docker.remove_container.assert_called_once_with(
            mock_container.container_id, force=True)

    def test_list(self):
        self.mock_docker.list_containers.return_value = []
        self.driver.list(self.context)
        self.mock_docker.list_containers.assert_called_once_with()

    def test_get_container_uuids(self):
        uuid = uuidutils.generate_uuid()
        uuid2 = uuidutils.generate_uuid()
        mock_container_list = [
            {'Names': ['/%s%s' % (consts.NAME_PREFIX, uuid)]},
            {'Names': ['/%s%s' % (consts.NAME_PREFIX, uuid2)]}]
        uuids = self.driver._get_container_uuids(mock_container_list)
        self.assertEqual(sorted([uuid, uuid2]), sorted(uuids))

    @mock.patch('zun.objects.container.Container.list')
    @mock.patch('zun.objects.container.Container.list_by_host')
    def test_get_local_containers(self, mock_list_by_host, mock_list):
        uuid = uuidutils.generate_uuid()
        uuid2 = uuidutils.generate_uuid()
        uuid3 = uuidutils.generate_uuid()
        mock_container = obj_utils.get_test_container(
            self.context, uuid=uuid, host='host')
        mock_container_2 = obj_utils.get_test_container(
            self.context, uuid=uuid2, host='host')
        mock_container_3 = obj_utils.get_test_container(
            self.context, uuid=uuid3, host='host2')

        def fake_container_list(context, filters):
            map = {}
            map[uuid] = mock_container
            map[uuid2] = mock_container_2
            map[uuid3] = mock_container_3
            return [map[u] for u in filters['uuid']]

        def fake_container_list_by_host(context, host):
            containers = [mock_container, mock_container_2, mock_container_3]
            return [c for c in containers if c.host == conf.CONF.host]

        mock_list.side_effect = fake_container_list
        mock_list_by_host.side_effect = fake_container_list_by_host

        # Containers in Docker matches DB records
        conf.CONF.set_override('host', 'host')
        docker_uuids = [uuid, uuid2]
        local_containers = self.driver._get_local_containers(
            self.context, docker_uuids)
        self.assertEqual(2, len(local_containers))
        self.assertIn(mock_container, local_containers)
        self.assertIn(mock_container_2, local_containers)
        self.assertNotIn(mock_container_3, local_containers)

        # Containers in Docker doesn't match DB records
        conf.CONF.set_override('host', 'host')
        docker_uuids = [uuid2, uuid3]
        local_containers = self.driver._get_local_containers(
            self.context, docker_uuids)
        self.assertEqual(3, len(local_containers))
        self.assertIn(mock_container, local_containers)
        self.assertIn(mock_container_2, local_containers)
        self.assertIn(mock_container_3, local_containers)

        # Containers are recorded in DB but missing in Docker
        conf.CONF.set_override('host', 'host')
        docker_uuids = []
        local_containers = self.driver._get_local_containers(
            self.context, docker_uuids)
        self.assertEqual(2, len(local_containers))
        self.assertIn(mock_container, local_containers)
        self.assertIn(mock_container_2, local_containers)
        self.assertNotIn(mock_container_3, local_containers)

        # Containers are present in Docker but not recorded in DB
        conf.CONF.set_override('host', 'host3')
        docker_uuids = [uuid2, uuid3]
        local_containers = self.driver._get_local_containers(
            self.context, docker_uuids)
        self.assertEqual(2, len(local_containers))
        self.assertNotIn(mock_container, local_containers)
        self.assertIn(mock_container_2, local_containers)
        self.assertIn(mock_container_3, local_containers)

    @mock.patch('zun.objects.container.Container.save')
    def test_update_containers_states(self, mock_save):
        mock_container = obj_utils.get_test_container(
            self.context, status='Running', host='host1')
        mock_container_2 = obj_utils.get_test_container(
            self.context, status='Stopped')
        conf.CONF.set_override('host', 'host2')
        with mock.patch.object(self.driver, 'list') as mock_list:
            mock_list.return_value = ([mock_container_2], [])
            self.assertEqual(mock_container.host, 'host1')
            self.assertEqual(mock_container.status, 'Running')
            self.driver.update_containers_states(
                self.context, [mock_container], mock.Mock())
            self.assertEqual(mock_container.host, 'host2')
            self.assertEqual(mock_container.status, 'Stopped')

    @mock.patch('zun.objects.container.Container.save')
    def test_a_removed_auto_remove_container_has_its_volumes_released(
            self, mock_save):
        # The sync is one of the two that notice; it marks the record and
        # has the volumes given back without waiting for the record to go.
        gone = obj_utils.get_test_container(
            self.context, status='Running', host='host1', auto_remove=True)
        still_there = obj_utils.get_test_container(
            self.context, status='Running', host='host1',
            uuid=uuidutils.generate_uuid(), container_id='other')
        conf.CONF.set_override('host', 'host1')
        compute = mock.Mock()
        with mock.patch.object(self.driver, 'list') as mock_list:
            mock_list.return_value = ([still_there], [gone])
            self.driver.update_containers_states(
                self.context, [gone], compute)
        self.assertEqual(consts.DELETED, gone.status)
        compute.release_volumes_of_removed.assert_called_once_with(
            self.context, gone)

    @mock.patch('zun.objects.container.Container.save')
    def test_a_container_found_exited_has_its_exit_code(self, mock_save):
        # The listing says "exited" and nothing more; the update the save
        # sends must carry the code this run ended with, not the last.
        container = obj_utils.get_test_container(
            self.context, status='Running', host='host1', exit_code=0)
        listed = obj_utils.get_test_container(
            self.context, status='Stopped', host='host1')
        conf.CONF.set_override('host', 'host1')
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': {'Running': False, 'ExitCode': 3}})
        with mock.patch.object(self.driver, 'list') as mock_list:
            mock_list.return_value = ([listed], [])
            self.driver.update_containers_states(
                self.context, [container], mock.Mock())

        self.assertEqual('Stopped', container.status)
        self.assertEqual(3, container.exit_code)
        mock_save.assert_called_once_with(self.context, if_unmoved=True)

    def test_heal_with_rebuilding_container(self):
        mock_compute_manager = mock.Mock()
        mock_container = obj_utils.get_test_container(
            self.context, status='Running',
            auto_heal=True, task_state=None)
        mock_container.project_id = 'the-containers-project'
        self.context.project_id = 'periodic-task'
        self.driver.heal_with_rebuilding_container(
            self.context, mock_container, mock_compute_manager)
        mock_compute_manager.container_rebuild.assert_called_once_with(
            mock.ANY, mock_container)
        used = mock_compute_manager.container_rebuild.call_args.args[0]
        self.assertEqual('the-containers-project', used.project_id)
        # The periodic task's own context, shared with the containers it
        # heals next and with the rebuild's thread, is left as it was.
        self.assertIsNot(self.context, used)
        self.assertEqual('periodic-task', self.context.project_id)

    @mock.patch('zun.compute.api.API.container_rebuild')
    def test_heal_with_rebuilding_exception(self, mock_container_rebuild):
        container = Container(self.context, **utils.get_test_container())
        container.status = consts.RUNNING
        mock_container_rebuild.side_effect = Exception
        self.driver.heal_with_rebuilding_container(
            self.context, container, mock.Mock())

    def test_show_success(self):
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': 'running'})
        mock_container = mock.MagicMock()
        self.driver.show(self.context, mock_container)
        self.mock_docker.inspect_container.assert_called_once_with(
            mock_container.container_id)

    def test_show_container_created(self):
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': 'created',
                          'Config': {'Cmd': ['fake_command']}})
        mock_container = mock.MagicMock(task_state=None)
        mock_container.status = consts.CREATING
        self.driver.show(self.context, mock_container)
        self.mock_docker.inspect_container.assert_called_once_with(
            mock_container.container_id)
        self.assertEqual(consts.CREATED, mock_container.status)

    def test_show_container_create_failed(self):
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': 'created',
                          'Config': {'Cmd': ['fake_command']}})
        mock_container = mock.MagicMock()
        mock_container.status = consts.ERROR
        self.driver.show(self.context, mock_container)
        self.mock_docker.inspect_container.assert_called_once_with(
            mock_container.container_id)
        self.assertEqual(consts.ERROR, mock_container.status)

    def test_show_fail_container_id_is_none(self):
        mock_container = mock.MagicMock()
        mock_container.container_id = None
        result_container = self.driver.show(self.context, mock_container)
        self.assertIsNone(result_container.container_id)

    def test_show_fail_container_status_error(self):
        with mock.patch.object(errors.APIError, '__str__',
                               return_value='404 Client Error: Not Found'):
            self.mock_docker.inspect_container = mock.Mock(
                side_effect=errors.APIError('Error', '', ''))
            mock_container = mock.MagicMock(auto_remove=False)
            result_container = self.driver.show(self.context, mock_container)
            self.mock_docker.inspect_container.assert_called_once_with(
                mock_container.container_id)
            self.assertEqual(result_container.status,
                             consts.ERROR)
            self.assertNotIn('404', result_container.status_reason)

    def test_show_container_status_error_stop(self):
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': {
                'Status': 'exited',
                'Error': 'Container start error.',
                'FinishedAt': '0001-01-01T00:00:00Z',
            }}
        )
        mock_container = mock.MagicMock(task_state=None)
        mock_container.status = 'Created'
        mock_container.Error = 'Container start error.'
        self.driver.show(self.context, mock_container)
        self.mock_docker.inspect_container.assert_called_once_with(
            mock_container.container_id
        )
        self.assertEqual(consts.STOPPED, mock_container.status)

    def test_show_container_status_error_unknown(self):
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': {
                'Status': 'Unknown',
                'Error': 'Container run error.',
                'FinishedAt': '0001-01-01T00:00:00Z',
            }}
        )
        mock_container = mock.MagicMock(task_state=None)
        mock_container.status = 'Running'
        mock_container.Error = 'Container run error.'
        self.driver.show(self.context, mock_container)
        self.mock_docker.inspect_container.assert_called_once_with(
            mock_container.container_id
        )
        self.assertEqual(consts.UNKNOWN, mock_container.status)

    def test_show_status_deleting(self):
        with mock.patch.object(errors.APIError, '__str__',
                               return_value='404 Client Error: Not Found') as mock_init:
            self.mock_docker.inspect_container = mock.Mock(
                side_effect=errors.APIError('Error', '', ''))
            mock_container = mock.MagicMock(status=consts.DELETING)
            result_container = self.driver.show(self.context, mock_container)
            self.mock_docker.inspect_container.assert_called_once_with(
                mock_container.container_id)
            self.assertEqual(result_container.status,
                             consts.DELETING)
            self.assertEqual(1, mock_init.call_count)

    def test_show_fail_api_error(self):
        with mock.patch.object(errors.APIError, '__str__',
                               return_value='test') as mock_init:
            self.mock_docker.inspect_container = mock.Mock(
                side_effect=errors.APIError('Error', '', ''))
            mock_container = mock.MagicMock()
            self.assertRaises(errors.APIError, self.driver.show,
                              self.context, mock_container)
            self.mock_docker.inspect_container.assert_called_once_with(
                mock_container.container_id)
            self.assertEqual(1, mock_init.call_count)

    def test_reboot(self):
        self.mock_docker.restart = mock.Mock()
        mock_container = mock.MagicMock()
        result_container = self.driver.reboot(
            self.context, mock_container, '30')
        self.mock_docker.restart.assert_called_once_with(
            mock_container.container_id, timeout=30)
        self.assertEqual(result_container.status,
                         consts.RUNNING)

    def test_stop(self):
        self.mock_docker.stop = mock.Mock()
        mock_container = mock.MagicMock()
        result_container = self.driver.stop(self.context, mock_container, '30')
        self.mock_docker.stop.assert_called_once_with(
            mock_container.container_id,
            timeout=30)
        self.assertEqual(result_container.status,
                         consts.STOPPED)

    def test_stop_reads_the_exit_code_at_once(self):
        self.mock_docker.stop = mock.Mock()
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': {'ExitCode': 137}})
        mock_container = mock.MagicMock(exit_code=0)

        self.driver.stop(self.context, mock_container, '30')

        self.assertEqual(137, mock_container.exit_code)

    def test_start(self):
        self.mock_docker.start = mock.Mock()
        mock_container = mock.MagicMock()
        result_container = self.driver.start(self.context, mock_container)
        self.mock_docker.start.assert_called_once_with(
            mock_container.container_id)
        self.assertEqual(result_container.status,
                         consts.RUNNING)

    def test_pause(self):
        self.mock_docker.pause = mock.Mock()
        mock_container = mock.MagicMock()
        result_container = self.driver.pause(self.context, mock_container)
        self.mock_docker.pause.assert_called_once_with(
            mock_container.container_id)
        self.assertEqual(result_container.status,
                         consts.PAUSED)

    def test_unpause(self):
        self.mock_docker.unpause = mock.Mock()
        mock_container = mock.MagicMock()
        result_container = self.driver.unpause(self.context, mock_container)
        self.mock_docker.unpause.assert_called_once_with(
            mock_container.container_id)
        self.assertEqual(result_container.status,
                         consts.RUNNING)

    def test_show_logs(self):
        self.mock_docker.logs = mock.Mock()
        mock_container = mock.MagicMock()
        self.driver.show_logs(self.context, mock_container)
        self.mock_docker.logs.assert_called_once_with(
            mock_container.container_id, True, True, False, False,
            'all', None)

    def test_execute_create(self):
        self.mock_docker.exec_create = mock.Mock(return_value={'Id': 'test'})
        mock_container = mock.MagicMock()
        exec_id = self.driver.execute_create(
            self.context, mock_container, 'ls')
        self.assertEqual('test', exec_id)
        self.mock_docker.exec_create.assert_called_once_with(
            mock_container.container_id, 'ls', stdin=False, tty=False)

    @mock.patch('zun.container.docker.utils.start_exec',
                return_value=('sock', b'he'))
    @mock.patch('zun.container.docker.utils.read_exec_output')
    def test_execute_run(self, mock_read, mock_start):
        mock_read.return_value = b'test'
        self.mock_docker.exec_inspect = mock.Mock(
            return_value={'ExitCode': 0})
        self.assertEqual((b'test', 0), self.driver.execute_run('test', 'ls'))
        mock_start.assert_called_once_with(self.mock_docker, 'test')
        # What arrived with the upgrade's headers is read first.
        mock_read.assert_called_once_with('sock',
                                          CONF.docker.execute_timeout,
                                          head=b'he')
        self.mock_docker.exec_inspect.assert_called_once()

    @mock.patch('zun.container.docker.utils.start_exec',
                return_value=('sock', b''))
    @mock.patch('zun.container.docker.utils.read_exec_output')
    def test_execute_run_timeout(self, mock_read, mock_start):
        mock_read.side_effect = socket.timeout()
        self.mock_docker.exec_inspect = mock.Mock()
        self.mock_docker.exec_inspect.return_value = {'Running': False}
        self.assertRaises(exception.Conflict,
                          self.driver.execute_run, 'test', 'sleep 60')
        # Asked only whether the command is still running, to kill it.
        self.mock_docker.exec_inspect.assert_called_once_with('test')

    def test_kill_successful_signal_is_none(self):
        self.mock_docker.kill = mock.Mock()
        mock_container = mock.MagicMock()
        self.driver.kill(self.context, mock_container, signal=None)
        self.mock_docker.kill.assert_called_once_with(
            mock_container.container_id)

    def test_kill_successful_signal_is_not_none(self):
        self.mock_docker.kill = mock.Mock()
        mock_container = mock.MagicMock()
        self.driver.kill(self.context, mock_container, signal='test')
        self.mock_docker.kill.assert_called_once_with(
            mock_container.container_id,
            'test')

    def test_a_signal_nothing_outlives_has_stopped_it(self):
        self.mock_docker.kill = mock.Mock()
        for signal in (None, 'None', 'KILL', 'SIGKILL', 'sigkill', '9', 9):
            container = mock.MagicMock(status=consts.RUNNING)
            self.driver.kill(self.context, container, signal=signal)
            self.assertEqual(consts.STOPPED, container.status, signal)

    def _brings_back(self, state):
        if isinstance(state, Exception):
            self.mock_docker.inspect_container.side_effect = state
        else:
            self.mock_docker.inspect_container.return_value = {
                'State': state}
        container = mock.MagicMock(
            status=consts.STOPPED, restart_policy={'Name': 'always'})
        return self.driver.brings_back(container)

    def test_one_dockerd_has_left_exited_is_not_brought_back(self):
        # dockerd decides at the exit: what it will start again is
        # restarting from then on. One with a policy that is only exited
        # ended well under on-failure, spent its retries, or was ended by
        # its owner -- and kept its volumes until it was deleted.
        self.assertFalse(self._brings_back(
            {'Running': False, 'Restarting': False, 'Status': 'exited'}))

    def test_one_dockerd_is_restarting_is(self):
        self.assertTrue(self._brings_back(
            {'Running': True, 'Restarting': True, 'Status': 'restarting'}))

    def test_one_that_runs_again_is(self):
        self.assertTrue(self._brings_back(
            {'Running': True, 'Restarting': False, 'Status': 'running'}))

    def test_one_dockerd_cannot_be_asked_about_keeps_its_volumes(self):
        self.assertTrue(self._brings_back(errors.APIError('busy')))

    def _killed_with_term(self, *states, signal='TERM'):
        self.mock_docker.kill = mock.Mock()
        self.mock_docker.inspect_container.side_effect = [
            {'State': state} for state in states]
        container = mock.MagicMock(status=consts.RUNNING)
        with mock.patch('time.sleep'):
            self.driver.kill(self.context, container, signal=signal)
        return container

    def test_one_that_ended_on_a_signal_that_ends_has_stopped(self):
        # `docker kill -s TERM`: an end like any other to the runtime,
        # and read as one of the container's own it kept the volumes of
        # one with a restart policy until it was deleted (production,
        # 2027-01-02, 14 of 14).
        for signal in ('TERM', 'SIGTERM', '15', 'INT', 'QUIT'):
            container = self._killed_with_term(
                {'Running': True, 'Restarting': False},
                {'Running': False, 'Restarting': False, 'Status': 'exited'},
                signal=signal)
            self.assertEqual(consts.STOPPED, container.status, signal)

    def test_not_one_the_runtime_is_bringing_back(self):
        # Its stop signal is another, so dockerd's restart was not called
        # off: it ends and is started again, and is not stopped.
        container = self._killed_with_term(
            {'Running': False, 'Restarting': True, 'Status': 'restarting'})
        self.assertEqual(consts.RUNNING, container.status)

    def test_not_one_that_runs_on_past_the_wait(self):
        self.mock_docker.kill = mock.Mock()
        self.mock_docker.inspect_container.return_value = {
            'State': {'Running': True, 'Restarting': False}}
        container = mock.MagicMock(status=consts.RUNNING)
        with mock.patch('time.sleep'), \
                mock.patch.object(DockerDriver, 'KILLED_WITHIN', 0):
            self.driver.kill(self.context, container, signal='TERM')
        self.assertEqual(consts.RUNNING, container.status)

    def test_a_signal_the_process_may_handle_has_not(self):
        # `docker kill -s USR1`: still running, and marked stopped it
        # was told of as restarted at the next look.
        self.mock_docker.kill = mock.Mock()
        for signal in ('USR1', 'SIGHUP', 'HUP', '1'):
            container = mock.MagicMock(status=consts.RUNNING)
            self.driver.kill(self.context, container, signal=signal)
            self.assertEqual(consts.RUNNING, container.status, signal)
        # Nor is it waited for: it is the process's to handle.
        self.mock_docker.inspect_container.assert_not_called()

    def test_resize(self):
        self.mock_docker.resize = mock.Mock()
        mock_container = mock.MagicMock()
        self.driver.resize(self.context, mock_container, "100", "100")
        self.mock_docker.resize.assert_called_once_with(
            mock_container.container_id, 100, 100)

    def test_a_size_asked_for_before_the_start_is_set_at_the_start(self):
        container = mock.MagicMock(container_id='c1')
        self.mock_docker.inspect_container.return_value = {
            'State': {'Running': False}}
        self.driver.resize_at_start(self.context, container, '33', '101')
        self.mock_docker.resize.assert_not_called()
        with mock.patch.object(self.driver, '_assert_wired'), \
                mock.patch.object(self.driver,
                                  '_prepare_passthrough_volumes'):
            self.driver.start(self.context, container)
            self.mock_docker.resize.assert_called_once_with('c1', 33, 101)
            # Once: the next start is not given it again.
            self.driver.start(self.context, container)
            self.mock_docker.resize.assert_called_once_with('c1', 33, 101)

    def test_a_size_that_came_after_the_start_is_set_at_once(self):
        container = mock.MagicMock(container_id='c1')
        self.mock_docker.inspect_container.return_value = {
            'State': {'Running': True}}
        self.driver.resize_at_start(self.context, container, 33, 101)
        self.mock_docker.resize.assert_called_once_with('c1', 33, 101)

    def test_a_size_that_cannot_be_set_does_not_fail_the_start(self):
        container = mock.MagicMock(container_id='c1')
        self.mock_docker.inspect_container.return_value = {
            'State': {'Running': True}}
        self.mock_docker.resize.side_effect = errors.APIError('no tty')
        self.driver.resize_at_start(self.context, container, 33, 101)

    def test_sizes_never_used_do_not_pile_up(self):
        self.mock_docker.inspect_container.return_value = {
            'State': {'Running': False}}
        for n in range(self.driver._SIZES_KEPT + 5):
            self.driver.resize_at_start(
                self.context, mock.MagicMock(container_id='c%d' % n), 1, 1)
        self.assertEqual(self.driver._SIZES_KEPT,
                         len(self.driver._sizes_at_start))
        self.assertNotIn('c0', self.driver._sizes_at_start)

    def _create_that_fails(self, container, networks):
        def wire(made_for, net, *args, **kwargs):
            return ([{'addr': '10.0.0.5', 'version': 4,
                      'port': 'port-' + net,
                      'preserve_on_delete': net == 'kept'}],
                    {'id': 'port-' + net, 'mac_address': 'mac'})

        with mock.patch('zun.network.neutron.NeutronAPI'
                        '.create_or_update_port', side_effect=wire), \
                mock.patch('zun.network.neutron.NeutronAPI'
                           '.delete_or_unbind_ports') as removed, \
                mock.patch('zun.common.utils.get_security_group_ids'), \
                mock.patch.object(self.driver, '_remove_resolv_conf') as dns, \
                mock.patch.object(self.driver, '_provision_network'), \
                mock.patch.object(
                    self.driver, '_release_networks_left_unused') as nets:
            self.assertRaises(
                errors.APIError, self.driver.create, self.context, container,
                {'path': '', 'image': '', 'repo': 'r', 'tag': 't'},
                [{'network': n, 'preserve_on_delete': n == 'kept'}
                 for n in networks], {})
        dns.assert_called_with(container)
        self.assertEqual(networks, nets.call_args[0][2])
        return [c[0] for c in removed.call_args_list]

    def _container_to_create(self):
        container = self.mock_default_container
        container.healthcheck = {}
        container.runtime = None
        container.addresses = {}
        container.container_id = None
        self.mock_docker.create_host_config = mock.Mock(return_value={})
        return container

    def test_a_create_that_was_refused_leaves_no_port(self):
        container = self._container_to_create()
        self.mock_docker.create_container.side_effect = errors.APIError(
            'invalid mount path')
        self.assertEqual([({'port-net1'}, {'port-net1'})],
                         self._create_that_fails(container, ['net1']))
        self.assertEqual({}, container.addresses)
        self.mock_docker.remove_container.assert_not_called()
        # One its owner brought is given back, not deleted.
        self.assertEqual([({'port-kept'}, set())],
                         self._create_that_fails(container, ['kept']))

    def test_a_create_that_failed_once_made_takes_the_container_too(self):
        container = self._container_to_create()
        self.mock_docker.create_container.side_effect = None
        self.mock_docker.create_container.return_value = {'Id': 'made'}
        self.mock_docker.inspect_container.side_effect = errors.APIError('x')
        # What cannot be undone does not hide why the create failed, nor
        # keep the rest from being undone.
        self.mock_docker.disconnect_container_from_network.side_effect = (
            errors.APIError('gone'))
        self.assertEqual(
            {'port-net1', 'port-net2'},
            set().union(*(ports for ports, _all in self._create_that_fails(
                container, ['net1', 'net2']))))
        self.mock_docker.remove_container.assert_called_once_with(
            'made', force=True)
        self.assertIsNone(container.container_id)

    def test_commit(self):
        self.mock_docker.commit = mock.Mock()
        mock_container = mock.MagicMock()
        self.driver.commit(self.context, mock_container, "repo", "tag")
        self.mock_docker.commit.assert_called_once_with(
            mock_container.container_id, "repo", "tag")

    def test_execute_resize(self):
        self.mock_docker.exec_resize = mock.Mock()
        fake_exec_id = 'fake_id'
        self.driver.execute_resize(fake_exec_id, "100", "100")
        self.mock_docker.exec_resize.assert_called_once_with(
            fake_exec_id, height=100, width=100)

    def test_get_host_info(self):
        self.mock_docker.info = mock.Mock()
        self.mock_docker.info.return_value = {'Containers': 10,
                                              'ContainersPaused': 0,
                                              'ContainersRunning': 8,
                                              'ContainersStopped': 2,
                                              'NCPU': 48,
                                              'Architecture': 'x86_64',
                                              'OSType': 'linux',
                                              'OperatingSystem': 'CentOS',
                                              'KernelVersion': '3.10.0-123',
                                              'Labels': ['dev.type=product'],
                                              'Runtimes': {'runc': {'path':
                                                           'docker-runc'}},
                                              'DockerRootDir': 'fake-dir'}
        host_info = self.driver.get_host_info()
        self.assertEqual(10, host_info['total_containers'])
        self.assertEqual(8, host_info['running_containers'])
        self.assertEqual(0, host_info['paused_containers'])
        self.assertEqual(2, host_info['stopped_containers'])
        self.assertEqual(48, host_info['cpus'])
        self.assertEqual('x86_64', host_info['architecture'])
        self.assertEqual('linux', host_info['os_type'])
        self.assertEqual('CentOS', host_info['os'])
        self.assertEqual('3.10.0-123', host_info['kernel_version'])
        self.assertEqual({"dev.type": "product"}, host_info['labels'])
        self.assertEqual('fake-dir', host_info['docker_root_dir'])

    def test_stats(self):
        self.mock_docker.stats = mock.Mock()
        mock_container = mock.MagicMock()
        self.mock_docker.stats.return_value = {
            'cpu_stats': {'cpu_usage': {'usage_in_usermode': 1000000000,
                                        'total_usage': 1000000000},
                          'system_cpu_usage': 1000000000000},
            'blkio_stats': {'io_service_bytes_recursive':
                            [{'major': 253, 'value': 10000000,
                              'minor': 4, 'op': 'Read'},
                             {'major': 253, 'value': 0,
                              'minor': 4, 'op': 'Write'},
                             {'major': 253, 'value': 0,
                              'minor': 4, 'op': 'Sync'},
                             {'major': 253, 'value': 10000000,
                              'minor': 4, 'op': 'Async'},
                             {'major': 253, 'value': 10000000,
                              'minor': 4, 'op': 'Total'}]},
            'memory_stats': {'usage': 104857600,
                             'limit': 1048576000},
            'networks': {'eth0':
                         {'tx_dropped': 0, 'rx_packets': 2, 'rx_bytes': 200,
                             'tx_errors': 0, 'rx_errors': 0, 'tx_bytes': 200,
                             'rx_dropped': 0, 'tx_packets': 2}}}
        stats_info = self.driver.stats(self.context, mock_container)
        self.assertEqual(0.1, stats_info['CPU %'])
        self.assertEqual(100, stats_info['MEM USAGE(MiB)'])
        self.assertEqual(1000, stats_info['MEM LIMIT(MiB)'])
        self.assertEqual(10, stats_info['MEM %'])
        self.assertEqual('10000000/0', stats_info['BLOCK I/O(B)'])
        self.assertEqual('200/200', stats_info['NET I/O(B)'])

    def test_stats_of_a_container_that_has_stopped_is_a_conflict(self):
        # What docker answers for a container that is not running, which is
        # what the record still calling it Running meets while a stop is
        # under way: the system counter and the memory figures left out.
        self.mock_docker.stats = mock.Mock(return_value={
            'read': '0001-01-01T00:00:00Z',
            'cpu_stats': {'cpu_usage': {'total_usage': 0},
                          'throttling_data': {}},
            'precpu_stats': {'cpu_usage': {'total_usage': 0},
                             'throttling_data': {}},
            'memory_stats': {},
            'blkio_stats': {'io_service_bytes_recursive': None}})
        e = self.assertRaises(exception.Conflict, self.driver.stats,
                              self.context, mock.MagicMock())
        self.assertEqual(409, e.code)
        self.assertIn('not running', str(e))

    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.disconnect_container_from_network')
    def test_network_detach(self, mock_detach):
        mock_container = mock.MagicMock()
        self.driver.network_detach(self.context, mock_container, 'network')
        mock_detach.assert_called_once_with(mock_container, 'network')

    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.connect_container_to_network')
    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.disconnect_container_from_network')
    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.get_or_create_network')
    def test_network_attach(self, mock_get_or_create, mock_disconnect,
                            mock_connect):
        mock_container = mock.Mock()
        mock_container.security_groups = None
        mock_container.addresses = {}
        requested_network = {'network': 'network',
                             'port': '',
                             'fixed_ip': '',
                             'preserve_on_delete': False}
        self.driver.network_attach(self.context, mock_container,
                                   requested_network)
        mock_connect.assert_called_once_with(mock_container,
                                             requested_network,
                                             security_groups=None)

    def test_network_attach_error(self):
        mock_container = mock.Mock()
        mock_container.security_groups = None
        mock_container.addresses = {'already-attached-net': []}
        requested_network = {'network': 'already-attached-net',
                             'port': '',
                             'fixed_ip': '',
                             'preserve_on_delete': False}
        self.assertRaises(exception.ZunException,
                          self.driver.network_attach,
                          self.context, mock_container, requested_network)

    @mock.patch('zun.common.utils.get_security_group_ids')
    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.connect_container_to_network')
    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.get_or_create_network')
    def test_network_attach_with_security_group(self, mock_get_or_create,
                                                mock_connect,
                                                mock_get_sec_group_id):
        test_sec_group_id = '84e3a4c1-c8cd-46b1-a0d9-c8c35f6a32a4'
        mock_container = mock.Mock()
        mock_container.security_groups = ['test_sec_group']
        mock_container.addresses = {}
        mock_get_sec_group_id.return_value = test_sec_group_id
        requested_network = {'network': 'network',
                             'port': '',
                             'fixed_ip': '',
                             'preserve_on_delete': False}
        self.driver.network_attach(self.context, mock_container,
                                   requested_network)
        mock_connect.assert_called_once_with(mock_container,
                                             requested_network,
                                             security_groups=test_sec_group_id)

    @mock.patch('zun.common.utils.execute')
    @mock.patch('zun.container.os_capability.linux.os_capability_linux'
                '.LinuxHost.get_mem_numa_info')
    @mock.patch('zun.container.os_capability.linux.os_capability_linux'
                '.LinuxHost.get_cpu_numa_info')
    @mock.patch('zun.container.docker.driver.DockerDriver'
                '.get_total_disk_for_container')
    @mock.patch('zun.container.docker.driver.DockerDriver'
                '.get_host_mem')
    @mock.patch(
        'zun.container.docker.driver.DockerDriver.get_host_info')
    def test_get_available_resources(self, mock_info, mock_mem,
                                     mock_disk, mock_numa_cpu, mock_numa_mem,
                                     mock_output):
        self.driver = DockerDriver()
        numa_cpu_info = defaultdict(list)
        numa_cpu_info['0'] = [0, 8]
        mock_numa_cpu.return_value = numa_cpu_info
        mock_numa_mem.return_value = [1024 * 32]
        mock_output.return_value = LSCPU_ON
        conf.CONF.set_override('floating_cpu_set', "0")
        mock_mem.return_value = (100 * units.Ki, 50 * units.Ki, 50 * units.Ki,
                                 50 * units.Ki)
        mock_info.return_value = {'total_containers': 10,
                                  'running_containers': 8,
                                  'paused_containers': 0,
                                  'stopped_containers': 2,
                                  'cpus': 48,
                                  'architecture': 'x86_64',
                                  'os_type': 'linux',
                                  'os': 'CentOS',
                                  'kernel_version': '3.10.0-123',
                                  'labels': {'dev.type': 'product'},
                                  'runtimes': ['runc'],
                                  'enable_cpu_pinning': False,
                                  'docker_root_dir': '/var/lib/docker'}
        mock_disk.return_value = (100, 20)
        data = self.driver.get_available_resources()
        self.assertEqual(_numa_topo_spec, data['numa_topology'].to_list())
        self.assertEqual(100, data['mem_total'])
        self.assertEqual(50, data['mem_free'], 50)
        self.assertEqual(50, data['mem_available'])
        self.assertEqual(10, data['total_containers'])
        self.assertEqual(8, data['running_containers'])
        self.assertEqual(0, data['paused_containers'])
        self.assertEqual(2, data['stopped_containers'])
        self.assertEqual(48, data['cpus'])
        self.assertEqual('x86_64', data['architecture'])
        self.assertEqual('linux', data['os_type'])
        self.assertEqual('CentOS', data['os'])
        self.assertEqual('3.10.0-123', data['kernel_version'])
        self.assertEqual({'dev.type': 'product'}, data['labels'])
        self.assertEqual(80, data['disk_total'])
        self.assertEqual(['runc'], data['runtimes'])

    def test_cpu_is_shares_alone_without_hard_limit(self):
        CONF.set_override('cpu_hard_limit', False, 'docker')
        self.assertEqual({'cpu_shares': 512}, docker_driver._cpu_limits(0.5))

    def test_cpu_hard_limit_adds_a_quota_over_the_cfs_period(self):
        self.assertEqual(
            {'cpu_shares': 512, 'cpu_quota': 50000, 'cpu_period': 100000},
            docker_driver._cpu_limits(0.5))
        self.assertEqual(
            {'cpu_shares': 2048, 'cpu_quota': 200000, 'cpu_period': 100000},
            docker_driver._cpu_limits(2))

    def test_cpu_hard_limit_quota_is_never_below_what_docker_accepts(self):
        # docker refuses a quota under 1ms; a create with one fails.
        self.assertEqual(1000, docker_driver._cpu_limits(0.001)['cpu_quota'])

    def _update_cpu(self, cpu):
        container = self.mock_default_container
        container.container_id = 'abc123'
        container.obj_reset_changes()
        container.cpu = cpu
        self.mock_docker.update_container = mock.Mock()
        self.driver.update(self.context, container)
        return self.mock_docker.update_container.call_args

    def test_update_restart_policy_is_the_runtimes_to_act_on(self):
        # `docker update --restart on-failure:3 c`.
        container = self.mock_default_container
        container.container_id = 'abc123'
        container.obj_reset_changes()
        container.restart_policy = {'Name': 'on-failure',
                                    'MaximumRetryCount': '3'}
        self.mock_docker.update_container = mock.Mock()

        self.driver.update(self.context, container)

        self.mock_docker.update_container.assert_called_once_with(
            'abc123', restart_policy={'Name': 'on-failure',
                                      'MaximumRetryCount': 3})

    def test_update_cpu_sends_shares_alone_without_hard_limit(self):
        CONF.set_override('cpu_hard_limit', False, 'docker')
        call = self._update_cpu(2.0)
        self.assertEqual(mock.call('abc123', cpu_shares=2048), call)

    def test_update_cpu_with_hard_limit_moves_the_quota_too(self):
        # A resize that sent shares alone would leave the old ceiling in
        # place: the container would be billed for cpus it cannot use.
        call = self._update_cpu(2.0)
        self.assertEqual(
            mock.call('abc123', cpu_shares=2048, cpu_quota=200000,
                      cpu_period=100000), call)

    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.connect_container_to_network')
    @mock.patch('zun.network.neutron.NeutronAPI.create_or_update_port')
    @mock.patch('zun.common.utils.get_security_group_ids')
    @mock.patch('zun.objects.container.Container.save')
    def test_create_with_cpu_hard_limit_sends_the_quota(
            self, mock_save, mock_get_security_group_ids,
            mock_create_or_update_port, mock_connect):
        self.mock_docker.create_host_config = mock.Mock(return_value={})
        self.mock_docker.create_container = mock.Mock(
            return_value={'Id': 'val1'})
        self.mock_docker.create_networking_config = mock.Mock(
            return_value={})
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': 'created',
                          'Config': {'Cmd': ['fake_command']}})
        mock_create_or_update_port.return_value = ([], {'mac_address': 'm'})
        container = self.mock_default_container
        container.status = 'Creating'
        container.healthcheck = {}
        self.driver._host.sp_disk_quota = True
        self.driver._host.storage_driver = 'overlay2'
        self.driver.create(self.context, container,
                           {'path': '', 'image': '', 'repo': 'test',
                            'tag': 'test'},
                           [{'network': 'fake-network'}], {})
        kwargs = self.mock_docker.create_host_config.call_args.kwargs
        self.assertEqual(1024, kwargs['cpu_shares'])
        self.assertEqual(100000, kwargs['cpu_quota'])
        self.assertEqual(100000, kwargs['cpu_period'])


class TestResolvConfForAVmRuntime(base.DriverTestCase):
    """The resolver a container can actually reach.

    docker puts its own at 127.0.0.11 for any container on a
    user-defined network and keeps what was asked for as that resolver's
    upstream. Under a VM runtime the loopback address inside the guest
    has nothing behind it, so every lookup fails with connection refused
    -- a compose file's `db` resolves nowhere while the network is fine.
    Bind-mounting the file is docker's own answer: a mount at
    /etc/resolv.conf makes it leave the file alone.
    """

    @mock.patch('zun.container.docker.driver.DockerDriver.'
                '_get_host_storage_info')
    def setUp(self, mock_get):
        super(TestResolvConfForAVmRuntime, self).setUp()
        self.driver = DockerDriver()
        self.state = self.useFixture(fixtures.TempDir()).path
        conf.CONF.set_override('state_path', self.state)

    def _container(self, dns=None, dns_search=None):
        return mock.Mock(uuid='c-1', dns=dns, dns_search=dns_search)

    def test_no_file_when_no_resolver_was_asked_for(self):
        """Without one there is nothing better than docker's own to offer."""
        self.assertIsNone(
            self.driver._write_resolv_conf(self._container()))

    def test_the_resolver_and_the_search_domain_are_written(self):
        path = self.driver._write_resolv_conf(
            self._container(dns=['1.1.1.1'], dns_search=['example.local']))

        written = open(path).read()
        self.assertIn('nameserver 1.1.1.1', written)
        self.assertIn('search example.local', written)

    def test_several_resolvers_each_get_a_line(self):
        path = self.driver._write_resolv_conf(
            self._container(dns=['1.1.1.1', '8.8.8.8']))

        written = open(path).read()
        self.assertIn('nameserver 1.1.1.1', written)
        self.assertIn('nameserver 8.8.8.8', written)

    def test_a_single_label_is_tried_in_the_search_domain_first(self):
        """ndots is how many dots a name needs to be tried whole first.

        With 0 a one-label service name went whole to the resolver, and
        `web` is a public top-level name that answers 127.0.53.53; with 1
        it is tried in the search domain first.
        """
        path = self.driver._write_resolv_conf(
            self._container(dns=['1.1.1.1'], dns_search=['example.local']))

        written = open(path).read()
        self.assertIn('options ndots:1', written)
        self.assertNotIn('ndots:0', written)

    def test_it_is_readable_by_the_container(self):
        path = self.driver._write_resolv_conf(
            self._container(dns=['1.1.1.1']))

        self.assertEqual(0o644, os.stat(path).st_mode & 0o777)

    def test_removing_the_container_takes_the_file(self):
        container = self._container(dns=['1.1.1.1'])
        path = self.driver._write_resolv_conf(container)

        self.driver._remove_resolv_conf(container)

        self.assertFalse(os.path.exists(path))

    def test_removing_one_that_was_never_written_is_quiet(self):
        self.driver._remove_resolv_conf(self._container())

    def test_the_subnets_resolvers_are_written_when_none_was_asked_for(self):
        path = self.driver._write_resolv_conf(
            self._container(), ['2001:4860:4860::8888'])

        written = open(path).read()
        self.assertIn('nameserver 2001:4860:4860::8888', written)
        self.assertIn('options ndots:1', written)

    def test_the_containers_own_resolver_wins_over_the_subnets(self):
        path = self.driver._write_resolv_conf(
            self._container(dns=['1.1.1.1']), ['10.0.0.2'])

        written = open(path).read()
        self.assertIn('nameserver 1.1.1.1', written)
        self.assertNotIn('10.0.0.2', written)


class TestSubnetResolvers(base.DriverTestCase):
    """A container docker's resolver cannot serve gets its subnets'.

    Under kata-qemu, the default runtime, a container that passed no --dns
    kept docker's resolv.conf, 127.0.0.11, and resolved nothing; a capsule
    on the same network, given its subnets' resolvers, resolved fine.
    """

    @mock.patch('zun.container.docker.driver.DockerDriver.'
                '_get_host_storage_info')
    def setUp(self, mock_get):
        super(TestSubnetResolvers, self).setUp()
        self.driver = DockerDriver()
        patcher = mock.patch('zun.network.neutron.NeutronAPI')
        self.neutron = patcher.start().return_value
        self.addCleanup(patcher.stop)
        dfc_patcher = mock.patch.object(docker_utils, 'docker_client')
        self.mock_docker = mock.MagicMock()
        dfc_patcher.start().return_value.__enter__.return_value = (
            self.mock_docker)
        self.addCleanup(dfc_patcher.stop)
        self.mock_default_container = obj_utils.get_test_container(
            self.context)
        self.subnets = {
            'net-1': [{'dns_nameservers': []},
                      {'dns_nameservers': ['2001:4860:4860::8888']}],
            'net-2': [{'dns_nameservers': ['10.0.0.2',
                                           '2001:4860:4860::8888']}],
        }
        self.neutron.list_subnets.side_effect = (
            lambda network_id: {'subnets': self.subnets[network_id]})

    def _resolvers(self, runtime, dns=None, networks=('net-1', 'net-2')):
        return self.driver._subnet_resolvers(
            self.context, mock.Mock(uuid='c-1', dns=dns), runtime,
            [{'network': n} for n in networks])

    def test_a_vm_runtime_gets_every_subnets_resolvers_once_in_order(self):
        self.assertEqual(['2001:4860:4860::8888', '10.0.0.2'],
                         self._resolvers('kata-qemu'))

    def test_gvisor_is_out_of_reach_too(self):
        self.assertEqual(['2001:4860:4860::8888', '10.0.0.2'],
                         self._resolvers('runsc'))

    def test_runc_keeps_dockers_resolver_and_neutron_is_not_asked(self):
        for runtime in ('runc', 'crun', 'io.containerd.runc.v2'):
            self.assertEqual([], self._resolvers(runtime))
        self.neutron.list_subnets.assert_not_called()

    def test_the_daemons_default_runtime_keeps_dockers_resolver(self):
        """None is what the driver uses when docker cannot be told one."""
        self.assertEqual([], self._resolvers(None))

    def test_a_container_that_asked_for_a_resolver_keeps_it(self):
        self.assertEqual([], self._resolvers('kata-qemu', dns=['1.1.1.1']))
        self.neutron.list_subnets.assert_not_called()

    def test_the_runtimes_said_to_reach_it_are_configurable(self):
        conf.CONF.set_override('docker_resolver_runtimes',
                               ['runc', 'kata-qemu'])
        self.assertEqual([], self._resolvers('kata-qemu'))

    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.connect_container_to_network')
    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.process_networking_config')
    @mock.patch('zun.network.kuryr_network.KuryrNetwork'
                '.get_or_create_network')
    @mock.patch('zun.common.utils.get_security_group_ids')
    @mock.patch('zun.objects.container.Container.save')
    def test_create_mounts_it_over_the_containers_resolv_conf(
            self, mock_save, mock_sg, mock_get_net, mock_process,
            mock_connect):
        conf.CONF.set_override(
            'state_path', self.useFixture(fixtures.TempDir()).path)
        self.mock_docker.create_host_config = mock.Mock(return_value={})
        self.mock_docker.create_container = mock.Mock(
            return_value={'Id': 'c-id'})
        self.mock_docker.inspect_image = mock.Mock(
            return_value={'Config': {'Cmd': ['sh']}})
        self.mock_docker.inspect_container = mock.Mock(
            return_value={'State': 'created', 'Config': {'Cmd': ['sh']}})
        container = self.mock_default_container
        container.runtime = 'kata-qemu'
        container.dns = None
        container.healthcheck = {}

        self.driver.create(self.context, container,
                           {'repo': 'test', 'tag': 'test'},
                           [{'network': 'net-2'}], {})

        binds = self.mock_docker.create_host_config.call_args[1]['binds']
        source = [path for path, bind in binds.items()
                  if bind['bind'] == '/etc/resolv.conf']
        self.assertEqual(1, len(source))
        with open(source[0]) as f:
            self.assertIn('nameserver 10.0.0.2', f.read())

    @mock.patch('zun.container.docker.driver.LOG')
    def test_no_subnet_naming_one_is_said(self, mock_log):
        self.subnets['net-1'] = [{'dns_nameservers': []}]

        self.assertEqual([], self._resolvers('kata-qemu',
                                             networks=('net-1',)))
        self.assertTrue(mock_log.warning.called)
