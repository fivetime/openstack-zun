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

"""A user its image has not: created all the same, and refused at the start.

docker looks the user up when the container starts, so the create answers
201 and the start fails, with the container left to be looked at and
removed. containerd looks it up when the container is made, so on a node
of this driver the create itself failed and left nothing: one client saw
either, by the node its container went to (tk-001-002, 2026-12-31).
"""

from unittest import mock

import grpc

from zun.common import consts
from zun.common import exception
from zun.compute import manager
from zun.container.cri import driver as cri_driver
from zun.criapi import api_pb2
from zun.tests import base


class _Runtime(grpc.RpcError):
    def __init__(self, text):
        self.text = text

    def code(self):
        return grpc.StatusCode.UNKNOWN

    def details(self):
        return self.text

    def __str__(self):
        return self.text


NO_USER = 'failed to create containerd container: no users found'
NO_GROUP = 'failed to create containerd container: no groups found'


class TestMadeWithoutIt(base.TestCase):

    def test_the_stand_in_has_no_user_and_says_what_it_is(self):
        config = api_pb2.ContainerConfig(
            linux=api_pb2.LinuxContainerConfig(
                security_context=api_pb2.LinuxContainerSecurityContext(
                    run_as_username='nosuchuser',
                    run_as_group=api_pb2.Int64Value(value=7),
                    supplemental_groups=[7, 8],
                    readonly_rootfs=True)),
            annotations={'kept': 'yes'})

        cri_driver._without_its_user(config)

        context = config.linux.security_context
        self.assertEqual('', context.run_as_username)
        self.assertFalse(context.HasField('run_as_user'))
        self.assertFalse(context.HasField('run_as_group'))
        self.assertEqual([], list(context.supplemental_groups))
        self.assertTrue(context.readonly_rootfs)
        self.assertEqual('yes', config.annotations['kept'])
        self.assertIn(cri_driver.STANDS_IN, config.annotations)


class TestTheCreate(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.container = mock.Mock(uuid='c-uuid', container_id=None,
                                   labels={}, user='nosuchuser')
        for name in ('_refuse_what_cri_cannot_carry',
                     '_refuse_shm_over_a_volume'):
            p = mock.patch.object(cri_driver, name)
            p.start()
            self.addCleanup(p.stop)
        for name in ('_create_pod_sandbox', '_undo_create'):
            p = mock.patch.object(self.driver, name)
            setattr(self, name.strip('_'), p.start())
            self.addCleanup(p.stop)
        p = mock.patch.object(self.driver, '_sandbox_of', return_value='sb')
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(self.driver, '_create_container')
        self.make = p.start()
        self.addCleanup(p.stop)

    def _create(self):
        return self.driver.create(self.context, self.container, 'image',
                                  [], {})

    def test_is_answered_as_docker_answers_it(self):
        for said in (NO_USER, NO_GROUP):
            self.make.reset_mock()
            self.make.side_effect = [_Runtime(said), None]

            made = self._create()

            self.assertEqual(consts.CREATED, made.status)
            self.assertEqual(2, self.make.call_count)
            self.assertNotIn('without_user', self.make.call_args_list[0][1])
            self.assertTrue(self.make.call_args_list[1][1]['without_user'])
            self.assertFalse(self.make.call_args_list[1][1]['start'])
            self.undo_create.assert_not_called()

    def test_the_stand_in_goes_into_the_sandbox_that_was_made(self):
        def make(context, capsule, container, volumes, **kwargs):
            if not kwargs.get('without_user'):
                raise _Runtime(NO_USER)
            self.assertEqual('sb', container.container_id)

        self.make.side_effect = make
        self._create()

    def test_any_other_failure_is_one_as_before(self):
        self.make.side_effect = _Runtime('failed to reserve container name')

        self.assertRaises(grpc.RpcError, self._create)

        self.assertEqual(1, self.make.call_count)
        self.undo_create.assert_called_once()

    def test_a_stand_in_that_cannot_be_made_either_is_undone(self):
        self.make.side_effect = [_Runtime(NO_USER), _Runtime('no room')]

        self.assertRaises(grpc.RpcError, self._create)

        self.undo_create.assert_called_once()


class TestTheStart(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.container = mock.Mock(uuid='c-uuid', container_id='stand-in',
                                   status_reason=None)
        for name in ('_sandbox_is_behind', '_sandbox_was_put_away',
                     '_left_for_the_start'):
            p = mock.patch.object(self.driver, name, return_value=False)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(self.driver, '_create_again_with_volumes')
        self.again = p.start()
        self.addCleanup(p.stop)

    def _status(self, annotations, state=None):
        self.driver.runtime_stub.ContainerStatus.return_value = mock.Mock(
            status=api_pb2.ContainerStatus(
                state=(api_pb2.ContainerState.CONTAINER_CREATED
                       if state is None else state),
                annotations=annotations))

    def test_a_stand_in_is_made_as_it_was_asked_for_and_that_fails(self):
        self._status({cri_driver.STANDS_IN: 'user'})
        self.again.side_effect = _Runtime(NO_USER)

        self.assertRaises(grpc.RpcError, self.driver.start,
                          self.context, self.container)

        self.again.assert_called_once()
        self.driver.runtime_stub.StartContainer.assert_not_called()
        # Left as it was, for the next start to fail the same way.
        self.assertEqual('stand-in', self.container.container_id)
        # As docker has it of a container that could not be started: read
        # as 0, a start that failed was a run that ended well.
        self.assertEqual(128, self.container.exit_code)

    def test_another_failure_of_the_making_says_nothing_of_how_it_ended(self):
        self._status({cri_driver.STANDS_IN: 'user'})
        self.container.exit_code = None
        self.again.side_effect = _Runtime('no room on device')

        self.assertRaises(grpc.RpcError, self.driver.start,
                          self.context, self.container)

        self.assertIsNone(self.container.exit_code)

    def test_one_made_as_asked_is_started_as_ever(self):
        self._status({})

        self.driver.start(self.context, self.container)

        self.again.assert_not_called()
        self.driver.runtime_stub.StartContainer.assert_called_once()

    def test_a_runtime_that_does_not_say_starts_it_as_ever(self):
        self.driver.runtime_stub.ContainerStatus.side_effect = _Runtime('x')

        self.driver.start(self.context, self.container)

        self.again.assert_not_called()


class TestWhatTheNodeLogs(base.TestCase):
    """What a tenant asked for and cannot have is not the node failing."""

    def _logged(self, error):
        with mock.patch.object(manager.LOG, 'exception') as stack, \
                mock.patch.object(manager.LOG, 'info') as info:
            manager.Manager._say_not_created('Unexpected exception: %s',
                                             error)
        return stack.call_count, info.call_count

    def test_a_user_its_image_has_not_is_said_without_a_stack(self):
        self.assertEqual((0, 1), self._logged(_Runtime(NO_USER)))

    def test_a_command_its_image_has_not_too(self):
        self.assertEqual((0, 1), self._logged(Exception(
            'exec: "nosuch": executable file not found in $PATH')))

    def test_what_may_be_the_node_keeps_its_stack(self):
        self.assertEqual((1, 0), self._logged(_Runtime('no room on device')))
        self.assertEqual((1, 0), self._logged(exception.ZunException('x')))

    def test_a_refusal_of_what_was_asked_too(self):
        self.assertEqual((0, 1), self._logged(exception.Invalid(
            'A group has to be given by number here')))

    def test_the_decorator_of_an_operation_says_it_the_same_way(self):
        from zun.common import utils

        class Operations(object):
            @utils.wrap_exception()
            def start(self, context, container):
                raise _Runtime(NO_USER)

            @utils.wrap_exception()
            def broke(self, context, container):
                raise _Runtime('no room on device')

        with mock.patch.object(utils.LOG, 'exception') as stack, \
                mock.patch.object(utils.LOG, 'info') as info:
            Operations().start(None, mock.Mock())
            self.assertEqual((0, 1), (stack.call_count, info.call_count))
            Operations().broke(None, mock.Mock())
            self.assertEqual((1, 1), (stack.call_count, info.call_count))

    def test_and_a_task_in_the_background(self):
        from zun.common import utils

        def start():
            raise _Runtime(NO_USER)

        def broke():
            raise _Runtime('no room on device')

        with mock.patch.object(utils.LOG, 'exception') as stack, \
                mock.patch.object(utils.LOG, 'info') as info:
            utils.say_what_a_task_raised(start, _Runtime(NO_USER))
            self.assertEqual((0, 1), (stack.call_count, info.call_count))
            utils.say_what_a_task_raised(broke, _Runtime('no room'))
            self.assertEqual((1, 1), (stack.call_count, info.call_count))


class TestAStartOfTheOwners(base.TestCase):
    """docker counts restarts since the owner last started the container.

    Its RestartCount goes back to 0 at a start of the owner's. Here it
    stayed: a container stopped and started by hand still read as one
    that had come back by itself, and one allowed three tries after a
    failure had none left for its next run (portainer-test, zun-worker4).
    """

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        for name in ('_sandbox_is_behind', '_sandbox_was_put_away',
                     '_left_for_the_start', '_stands_in'):
            p = mock.patch.object(self.driver, name, return_value=False)
            p.start()
            self.addCleanup(p.stop)
        self.container = mock.Mock(
            uuid='c-uuid', container_id='c', status_reason=None,
            restart_count=3,
            healthcheck={'test': ['CMD', 'true'], 'k8s_probe_state': {
                'restarts': 3, 'last_restart_probe': 'x', 'kept': 1}})

    def test_the_wait_before_a_restart_starts_over_too(self):
        # docker's back-off starts again at a start by hand. Here it was
        # kept: an owner who mended what the container was failing on and
        # started it waited a minute for its next try (portainer-test).
        self.driver._restart_waits = {
            'c-uuid': {'instance': 'c', 'delay': 32, 'due': 0,
                       'restarted': 0},
            'another': {'instance': 'd', 'delay': 8, 'due': 0,
                        'restarted': 0}}

        self.driver.start(self.context, self.container)

        self.assertEqual(['another'], list(self.driver._restart_waits))

    def test_starts_the_count_again(self):
        self.driver.start(self.context, self.container)

        self.assertEqual(0, self.container.restart_count)
        self.assertEqual({'test': ['CMD', 'true'],
                          'k8s_probe_state': {'restarts': 0, 'kept': 1}},
                         self.container.healthcheck)

    def test_the_mark_of_its_stop_does_not_outlive_the_start(self):
        # The mark was cleared by the next look that found the container
        # running. One that ended within a second of its start was never
        # found so, still read as stopped by its owner, and its restart
        # policy let it lie (openstack-test, zun-worker4).
        self.container.status_detail = self.driver.STOPPED_BY_OWNER
        with mock.patch.object(self.driver, '_record_start') as started:
            self.driver.start(self.context, self.container)

        self.assertIsNone(self.container.status_detail)
        started.assert_called_once_with(self.container)

    def test_the_last_run_s_exit_does_not_outlive_the_start(self):
        self.container.status_detail = 'exit:3'
        with mock.patch.object(self.driver, '_record_start'):
            self.driver.start(self.context, self.container)

        self.assertIsNone(self.container.status_detail)

    def test_a_start_that_fails_keeps_the_mark(self):
        self.container.status_detail = self.driver.STOPPED_BY_OWNER
        self.driver.runtime_stub.StartContainer.side_effect = (
            cri_driver.grpc.RpcError())
        with mock.patch.object(self.driver, '_record_start'):
            try:
                self.driver.start(self.context, self.container)
            except Exception:
                pass

        self.assertEqual(self.driver.STOPPED_BY_OWNER,
                         self.container.status_detail)

    def test_one_never_restarted_is_left_as_it_is(self):
        self.container.restart_count = 0
        self.container.healthcheck = None

        self.driver.start(self.context, self.container)

        self.assertIsNone(self.container.healthcheck)

    def test_a_start_that_fails_keeps_the_count(self):
        self.driver.runtime_stub.StartContainer.side_effect = _Runtime('x')

        self.assertRaises(grpc.RpcError, self.driver.start,
                          self.context, self.container)

        self.assertEqual(3, self.container.restart_count)
