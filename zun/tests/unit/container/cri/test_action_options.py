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

"""API 1.54 on the CRI driver: carried where it can be, refused elsewhere."""

import os
from unittest import mock

import grpc

from zun.common import exception
import zun.conf
from zun.container.cri import commit as cri_commit
from zun.container.cri import driver as cri_driver
from zun.criapi import api_pb2
from zun.tests import base
from zun.websocket import gate_permit
from zun.websocket import log_follow

CONF = zun.conf.CONF


class TestApplyChanges(base.TestCase):

    def test_each_instruction_lands_in_the_config(self):
        config = {'Env': ['PATH=/bin', 'A=old'], 'Labels': {'k': 'v'}}
        cri_commit.apply_changes(config, [
            'CMD ["nginx", "-g", "daemon off;"]',
            'ENTRYPOINT /docker-entrypoint.sh',
            'ENV A=new B="two words"',
            'ENV C legacy form',
            'LABEL x=y "z"=1',
            'EXPOSE 80 53/udp',
            'VOLUME ["/data"]',
            'VOLUME /a /b',
            'STOPSIGNAL SIGQUIT',
            'USER 1000:1000',
            'WORKDIR /srv'])

        self.assertEqual(['nginx', '-g', 'daemon off;'], config['Cmd'])
        self.assertEqual(['/bin/sh', '-c', '/docker-entrypoint.sh'],
                         config['Entrypoint'])
        self.assertEqual(['PATH=/bin', 'A=new', 'B=two words',
                          'C=legacy form'], config['Env'])
        self.assertEqual({'k': 'v', 'x': 'y', 'z': '1'}, config['Labels'])
        self.assertEqual({'80/tcp': {}, '53/udp': {}},
                         config['ExposedPorts'])
        self.assertEqual({'/data': {}, '/a': {}, '/b': {}},
                         config['Volumes'])
        self.assertEqual('SIGQUIT', config['StopSignal'])
        self.assertEqual('1000:1000', config['User'])
        self.assertEqual('/srv', config['WorkingDir'])

    def test_an_instruction_commit_does_not_apply_is_refused(self):
        for bad in ('RUN true', 'LABEL novalue', 'ONBUILD RUN x'):
            self.assertRaises(ValueError, cri_commit.apply_changes, {},
                              [bad])


class TestCriActionOptions(base.TestCase):

    def setUp(self):
        super(TestCriActionOptions, self).setUp()
        self.drv = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.drv.runtime_stub = mock.Mock()
        self.drv.task_stub = mock.Mock()
        self.container = mock.Mock(container_id='cid', uuid='u')

    def test_a_stop_signal_is_sent_first_then_the_stop(self):
        status = mock.Mock()
        status.status.state = api_pb2.CONTAINER_EXITED
        self.drv.runtime_stub.ContainerStatus.return_value = status

        self.drv.stop(mock.Mock(), self.container, 9, signal='SIGINT')

        kill = self.drv.task_stub.Kill.call_args[0][0]
        self.assertEqual(2, kill.signal)
        stop = self.drv.runtime_stub.StopContainer.call_args[0][0]
        self.assertEqual(0, stop.timeout)

    def test_a_process_that_ignores_it_is_stopped_after_the_grace(self):
        status = mock.Mock()
        status.status.state = api_pb2.CONTAINER_RUNNING
        self.drv.runtime_stub.ContainerStatus.return_value = status
        with mock.patch.object(cri_driver.time, 'sleep'), \
                mock.patch.object(cri_driver.time, 'time',
                                  side_effect=[0, 1, 5]):
            self.drv.stop(mock.Mock(), self.container, 2, signal='SIGINT')

        stop = self.drv.runtime_stub.StopContainer.call_args[0][0]
        self.assertEqual(2, stop.timeout)

    def test_a_vanished_container_counts_as_exited(self):
        self.drv.runtime_stub.ContainerStatus.side_effect = grpc.RpcError()

        self.assertTrue(self.drv._exited_within(self.container, 5))

    def test_without_a_signal_the_stop_is_as_before(self):
        self.drv.stop(mock.Mock(), self.container, 9)

        self.drv.task_stub.Kill.assert_not_called()
        self.assertEqual(
            9, self.drv.runtime_stub.StopContainer.call_args[0][0].timeout)

    def test_the_exit_code_is_read_as_soon_as_it_stopped(self):
        """Not at the next sync: the stop's own notification carries it."""
        self.container.exit_code = 0
        status = mock.Mock()
        status.status.exit_code = 137
        self.drv.runtime_stub.ContainerStatus.return_value = status

        self.drv.stop(mock.Mock(), self.container, 9)

        self.assertEqual(137, self.container.exit_code)
        self.assertEqual(cri_driver.CriDriver.STOPPED_BY_OWNER,
                         self.container.status_detail)

    def test_an_unreadable_exit_code_does_not_fail_the_stop(self):
        self.container.exit_code = 0
        self.drv.runtime_stub.ContainerStatus.side_effect = grpc.RpcError()

        self.drv.stop(mock.Mock(), self.container, 9)

        self.assertEqual(0, self.container.exit_code)

    def test_exec_detached_is_refused(self):
        self.assertRaises(exception.Invalid, self.drv.execute_detached, 'e')

    def test_a_streamed_exec_takes_a_terminal_and_its_setting(self):
        self.drv.runtime_stub.Exec.return_value = mock.Mock(url='http://u')

        target = self.drv.execute_create_stream(
            mock.Mock(), self.container, ['env'], True, tty=True,
            environment={'A': 'b c;$x'}, workdir='/srv')

        request = self.drv.runtime_stub.Exec.call_args[0][0]
        self.assertTrue(request.tty)
        self.assertFalse(request.stderr)
        self.assertEqual(
            ['/bin/sh', '-c',
             "export A='b c;$x'; cd /srv && exec \"$@\"", 'sh', 'env'],
            list(request.cmd))
        # Named, for its terminal's size to be left under.
        self.assertEqual(target['exec_id'], target['size_key'])
        self.assertTrue(target['exec_id'])

    def _a_gate_on_this_node(self):
        import tempfile
        where = tempfile.mkdtemp()
        self.addCleanup(os.rmdir, where)
        key = os.path.join(where, 'key')
        self.addCleanup(lambda: os.path.exists(key) and os.unlink(key))
        CONF.set_override('gate_key_file', key, group='websocket_proxy')
        CONF.set_override('cri_log_root', where)
        self.container.uuid = '0b0f6c4e-3c1e-4d7c-9a51-0d1f1c6b7a10'
        self.container.tty = True

    def test_an_attach_carries_a_permit_for_its_container_alone(self):
        self._a_gate_on_this_node()

        target = self.drv.attach_stream_target(mock.Mock(), self.container)

        uuid, may, said = gate_permit.open_permit(target['permit'])
        self.assertEqual(self.container.uuid, uuid)
        self.assertEqual({'look', 'join', 'read', 'size'}, set(may))
        self.assertTrue(said['tty'])
        self.assertEqual(self.container.uuid, said['size_key'])
        self.assertEqual(target['offset'], said['offset'])

    def test_a_followed_log_carries_a_mark_for_that_log_and_place(self):
        self._a_gate_on_this_node()
        self.container.container_id = 'cri-1'

        url = self.drv.get_logs_url(mock.Mock(), self.container,
                                    stdout=True, stderr=False)

        uuid, offset, stdout, stderr = log_follow.parse(url)
        self.assertLess(len(url), 255)
        opened = gate_permit.open_log({
            'uuid': uuid, 'offset': offset, 'stdout': stdout,
            'stderr': stderr, 'mark': log_follow.permit_of(url)})
        self.assertEqual((self.container.uuid, frozenset(['read'])),
                         opened[:2])
        self.assertFalse(opened[2]['stderr'])

    def test_a_terminal_exec_carries_a_permit_for_its_size_alone(self):
        self._a_gate_on_this_node()
        self.drv.runtime_stub.Exec.return_value = mock.Mock(url='http://u')

        target = self.drv.execute_create_stream(
            mock.Mock(), self.container, ['sh'], True, tty=True)

        uuid, may, said = gate_permit.open_permit(target['permit'])
        self.assertIsNone(uuid)
        self.assertEqual({'size'}, set(may))
        self.assertEqual(target['exec_id'], said['size_key'])

    def test_with_no_gate_a_session_carries_no_permit(self):
        self.container.uuid = '0b0f6c4e-3c1e-4d7c-9a51-0d1f1c6b7a10'
        self.container.container_id = 'cri-1'

        target = self.drv.attach_stream_target(mock.Mock(), self.container)
        url = self.drv.get_logs_url(mock.Mock(), self.container)

        self.assertIsNone(target['permit'])
        self.assertIsNone(log_follow.permit_of(url))

    def test_top_with_no_arguments_said_is_ps_ef(self):
        """Also as 'None', which is how a client that sends none arrives.

        It was run as `ps None`, and a process of that name was a row of
        every process list on this driver.
        """
        for said in (None, '', 'None'):
            with mock.patch.object(self.drv, '_exec_in_container',
                                   return_value=(0, 'PID CMD\n1 sh\n',
                                                 '')) as ran:
                self.drv.top(mock.Mock(), self.container, said)
            self.assertEqual(['ps', '-ef'], ran.call_args[0][1])

    def test_top_with_arguments_is_given_them(self):
        with mock.patch.object(self.drv, '_exec_in_container',
                               return_value=(0, 'PID CMD\n1 sh\n',
                                             '')) as ran:
            self.drv.top(mock.Mock(), self.container, '-o pid,comm')
        self.assertEqual(['ps', '-o', 'pid,comm'], ran.call_args[0][1])

    def test_a_streamed_exec_without_options_is_the_command_alone(self):
        self.drv.runtime_stub.Exec.return_value = mock.Mock(url='http://u')

        target = self.drv.execute_create_stream(
            mock.Mock(), self.container, ['id'], False)

        self.assertEqual(['id'], list(
            self.drv.runtime_stub.Exec.call_args[0][0].cmd))
        self.assertIsNone(target['exec_id'])

    def test_a_streamed_exec_as_another_user_is_still_refused(self):
        self.assertRaises(exception.Invalid, self.drv.execute_create_stream,
                          mock.Mock(), self.container, ['id'], False,
                          user='1000')
        self.drv.runtime_stub.Exec.assert_not_called()

    def test_a_command_left_running_holds_none_of_the_execs_output(self):
        with mock.patch.object(self.drv, '_exec_in_container',
                               return_value=(0, b'', b'')) as run:
            self.drv.execute_left_running(mock.Mock(), self.container,
                                          ['sleep', '300'])
        self.assertEqual(
            ['/bin/sh', '-c', '"$@" </dev/null >/dev/null 2>&1 &', 'sh',
             'sleep', '300'], run.call_args[0][1])

    def test_a_size_set_from_outside_is_left_for_the_session(self):
        import tempfile

        from zun.websocket import sizes
        root = tempfile.mkdtemp()
        self.addCleanup(__import__('shutil').rmtree, root, True)
        cri_driver.CONF.set_override('cri_log_root', root)
        self.addCleanup(cri_driver.CONF.clear_override, 'cri_log_root')
        key = '6f1e2d3c-0000-4000-8000-aabbccddeeff'
        self.container.uuid = key

        self.drv.execute_resize(key, 41, 133)
        self.assertEqual((41, 133), sizes.read(sizes.root(root), key))
        self.drv.resize(mock.Mock(), self.container, 24, 80)
        self.assertEqual((24, 80), sizes.read(sizes.root(root), key))
        self.assertRaises(exception.Invalid, self.drv.execute_resize,
                          '../etc', 1, 1)

    def _attach_address(self, tty, key_file):
        cri_driver.CONF.set_override('gate_key_file', key_file,
                                     group='websocket_proxy')
        self.addCleanup(cri_driver.CONF.clear_override, 'gate_key_file',
                        group='websocket_proxy')
        self.container.uuid = '6f1e2d3c-0000-4000-8000-aabbccddeeff'
        self.container.container_id = 'c1'
        self.container.tty = tty
        self.container.interactive = True
        self.drv.runtime_stub.Attach.return_value = mock.Mock(
            url='http://127.0.0.1:1/attach/t')
        return self.drv.get_websocket_url(mock.Mock(), self.container)

    def test_a_terminal_s_attach_address_carries_a_mark_for_its_size(self):
        import tempfile

        from zun.websocket import gate_permit
        root = tempfile.mkdtemp()
        self.addCleanup(__import__('shutil').rmtree, root, True)
        url = self._attach_address(True, root + '/key')

        address, _sep, mark = url.partition('#size=')
        self.assertEqual('http://127.0.0.1:1/attach/t', address)
        self.assertEqual(
            {'size_key': self.container.uuid},
            gate_permit.open_size({'uuid': self.container.uuid,
                                   'mark': mark})[2])
        # Kept in a column of 255.
        self.assertLess(len(url), 120)

    def test_an_attach_address_is_as_it_was_without_a_gate_or_terminal(self):
        import tempfile
        root = tempfile.mkdtemp()
        self.addCleanup(__import__('shutil').rmtree, root, True)
        self.assertEqual('http://127.0.0.1:1/attach/t',
                         self._attach_address(True, ''))
        self.assertEqual('http://127.0.0.1:1/attach/t',
                         self._attach_address(False, root + '/key'))

    def _unpacked_with(self, **options):
        with mock.patch.object(self.drv, '_run_or_raise') as run, \
                mock.patch.object(self.drv, '_exec_in_container'):
            self.drv.put_archive(mock.Mock(), self.container, '/x', b't',
                                 **options)
        return [call[0][1] for call in run.call_args_list
                if call[0][1][0] == 'tar'][0]

    def test_put_archive_gives_the_files_to_the_container_s_user(self):
        """What podman asks with every copy, and docker's `cp -a`.

        It was refused, so no `podman cp` into a container of this driver
        worked. The archive is unpacked by the container's own user, and
        told not to keep the owners written in it the files are that
        user's -- which is all the option asks.
        """
        argv = self._unpacked_with(copy_uidgid=True)

        self.assertEqual('tar', argv[0])
        self.assertIn('-o', argv)
        self.assertEqual(['-C', '/x'], argv[-2:])

    def test_put_archive_keeps_the_owners_in_the_archive_otherwise(self):
        self.assertNotIn('-o', self._unpacked_with())

    @staticmethod
    def _archive(*members):
        import io
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w') as archive:
            for name, is_dir in members:
                info = tarfile.TarInfo(name)
                info.type = tarfile.DIRTYPE if is_dir else tarfile.REGTYPE
                archive.addfile(info)
        return buf.getvalue()

    def test_put_archive_takes_what_docker_cp_always_asks(self):
        # `docker cp` sends noOverwriteDirNonDir with every copy.
        data = self._archive(('a', True), ('a/b', False))
        with mock.patch.object(self.drv, '_run_or_raise') as run, \
                mock.patch.object(self.drv, '_exec_in_container',
                                  return_value=(0, b'', b'')) as look:
            self.drv.put_archive(mock.Mock(), self.container, '/x', data,
                                 no_overwrite_dir_non_dir=True)
        self.assertIn(['tar', '-xf'],
                      [c[0][1][:2] for c in run.call_args_list])
        script = look.call_args_list[0][0][1]
        self.assertEqual(self.drv._DIR_FOR_NON_DIR, script[2])
        self.assertEqual('/x', script[4])

    def test_put_archive_puts_no_file_where_a_directory_is(self):
        data = self._archive(('a', False))
        with mock.patch.object(self.drv, '_run_or_raise') as run, \
                mock.patch.object(self.drv, '_exec_in_container',
                                  return_value=(3, b'a\n', b'')):
            self.assertRaises(exception.Invalid, self.drv.put_archive,
                              mock.Mock(), self.container, '/x', data,
                              no_overwrite_dir_non_dir=True)
        self.assertNotIn(['tar', '-xf'],
                         [c[0][1][:2] for c in run.call_args_list])

    def test_commit_passes_its_options_to_the_helper(self):
        with mock.patch.object(self.drv, '_run_commit_cli',
                               return_value={'digest': 'd'}) as cli:
            self.drv.commit(mock.Mock(), mock.Mock(
                container_id='cid', uuid='u', image='alpine',
                entrypoint=None, command=None, environment=None,
                workdir=None, user=None, labels=None,
                exposed_ports=None), 'r/app', '1',
                message='m', author='a', changes=['ENV A=1'], pause=False)

        request = cli.call_args[0][0]
        self.assertEqual(('m', 'a', ['ENV A=1']),
                         (request['message'], request['author'],
                          request['changes']))

    def test_commit_refuses_a_bad_change_itself(self):
        with mock.patch.object(self.drv, '_run_commit_cli') as cli:
            self.assertRaises(exception.Invalid, self.drv.commit,
                              mock.Mock(), self.container, 'r', '1',
                              changes=['RUN rm -rf /'])
        cli.assert_not_called()

    def test_a_variable_without_a_value_is_refused_at_create(self):
        container = mock.Mock(extra_hosts=None, ulimits=None, shm_size=None,
                              init=None, tmpfs=None, group_add=None,
                              environment={'A': '1', 'B': None, 'C': None})
        error = self.assertRaises(
            exception.Invalid, cri_driver._refuse_what_cri_cannot_carry,
            container)

        self.assertIn('B, C', str(error))
