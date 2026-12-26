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

"""The readings a bill is worked out from.

Taken on a schedule, one call for the whole host. Without this the
driver falls back to the base class, which answers nothing at all --
and nothing at all is what a tenant is then charged for the CPU and
the traffic they used.
"""

from unittest import mock

import grpc

from zun.container.cri import driver as cri_driver
from zun.criapi import api_pb2
from zun.tests import base


def _value(number):
    return mock.Mock(value=number)


def _stat(container_id, cpu_ns=100, memory=2048):
    return mock.Mock(attributes=mock.Mock(id=container_id),
                     cpu=mock.Mock(timestamp=1792186233123456789,
                                   usage_core_nano_seconds=_value(cpu_ns)),
                     memory=mock.Mock(working_set_bytes=_value(memory)))


class SampleCountersTest(base.TestCase):

    def setUp(self):
        super(SampleCountersTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()
        self.containers = [
            mock.Mock(uuid='u-1', container_id='c-1', memory='256'),
            mock.Mock(uuid='u-2', container_id='c-2', memory=None)]

    def _sample(self, stats=None, networks=None, processes=None):
        if stats is None:
            stats = [_stat('c-1'), _stat('c-2', 200)]
        self.driver.runtime_stub.ListContainerStats.return_value = mock.Mock(
            stats=stats)
        with mock.patch.object(self.driver, '_sandbox_figures',
                               return_value=(networks or {},
                                             processes or {})):
            return self.driver.sample_counters({}, self.containers)

    def test_one_call_answers_for_every_container(self):
        found = self._sample()

        self.assertEqual({'u-1', 'u-2'}, set(found))
        self.assertEqual(
            1, self.driver.runtime_stub.ListContainerStats.call_count)

    def test_the_cpu_counter_is_carried_as_the_runtime_gave_it(self):
        found = self._sample()

        self.assertEqual(200, found['u-2']['cpu']['total_ns'])

    def test_the_reading_time_is_in_the_form_every_driver_uses(self):
        """The CRI says nanoseconds since the epoch; docker says RFC 3339.

        A consumer was written for docker's form and every reading from a
        CRI node raised in it -- so the driver converts at the source.
        """
        found = self._sample()

        self.assertEqual('2026-10-16T21:30:33.123456+00:00',
                         found['u-2']['timestamp'])

    def test_a_stopped_container_is_not_a_reading(self):
        """The CRI answers a stopped one with zeros and no time."""
        stats = [_stat('c-1'), _stat('c-2')]
        stats[0].cpu.timestamp = 0

        found = self._sample(stats=stats)

        self.assertEqual({'u-2'}, set(found))

    def test_the_runtimes_own_message_is_read(self):
        """From the CRI's real protobuf, not a hand-made shape."""
        from zun.criapi import api_pb2
        stats = [api_pb2.ContainerStats(
            attributes=api_pb2.ContainerAttributes(id='c-1'),
            cpu=api_pb2.CpuUsage(
                timestamp=1792186233123456789,
                usage_core_nano_seconds=api_pb2.UInt64Value(value=5000)),
            memory=api_pb2.MemoryUsage(
                working_set_bytes=api_pb2.UInt64Value(value=4096)))]

        found = self._sample(stats=stats)

        self.assertEqual({'u-1'}, set(found))
        self.assertEqual(5000, found['u-1']['cpu']['total_ns'])
        self.assertEqual(4096, found['u-1']['memory']['usage'])
        self.assertEqual('2026-10-16T21:30:33.123456+00:00',
                         found['u-1']['timestamp'])

    def test_there_is_no_invented_system_figure(self):
        """A reader dividing by it would divide by something made up here."""
        found = self._sample()

        self.assertIsNone(found['u-1']['cpu']['system_ns'])

    def test_the_limit_is_the_one_the_container_was_made_with(self):
        """The runtime's statistics carry none; the record does.

        Left empty, a client had a usage and nothing to set it against:
        no percentage of memory for any container on this driver.
        """
        found = self._sample()

        self.assertEqual(256 * 1024 * 1024, found['u-1']['memory']['limit'])
        self.assertIsNone(found['u-2']['memory']['limit'])

    def test_a_limit_that_is_not_a_number_is_none(self):
        self.containers[0].memory = 'plenty'

        self.assertIsNone(self._sample()['u-1']['memory']['limit'])

    def test_the_processes_of_its_sandbox_are_its_own(self):
        found = self._sample(processes={'c-1': 7})

        self.assertEqual({'current': 7}, found['u-1']['pids'])
        self.assertNotIn('pids', found['u-2'])

    def test_a_container_this_host_does_not_hold_is_ignored(self):
        found = self._sample(stats=[_stat('c-1'), _stat('someone-elses')])

        self.assertEqual({'u-1'}, set(found))

    def test_network_counters_are_attached_when_the_sandbox_had_them(self):
        found = self._sample(networks={'c-1': {'eth0': {'rx_bytes': 5,
                                                        'tx_bytes': 9}}})

        self.assertEqual(5, found['u-1']['networks']['eth0']['rx_bytes'])
        self.assertNotIn('networks', found['u-2'])

    def test_a_host_that_will_not_answer_reports_nothing_rather_than_zeros(
            self):
        self.driver.runtime_stub.ListContainerStats.side_effect = \
            cri_driver.grpc.RpcError()

        with mock.patch.object(self.driver, '_sandbox_figures',
                               return_value=({}, {})):
            self.assertEqual({}, self.driver.sample_counters(
                {}, self.containers))

    def test_containers_without_an_id_are_not_asked_about(self):
        self.containers = [mock.Mock(uuid='u-3', container_id=None)]

        self.assertEqual({}, self.driver.sample_counters({}, self.containers))
        self.driver.runtime_stub.ListContainerStats.assert_not_called()


class SandboxNetworksTest(base.TestCase):

    def setUp(self):
        super(SandboxNetworksTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()

    def _sandbox(self, sandbox_id, name='eth0', rx=11, tx=22, present=True):
        interface = mock.Mock(name_=name, rx_bytes=_value(rx),
                              tx_bytes=_value(tx))
        interface.name = name
        network = mock.Mock(default_interface=interface)
        network.HasField = lambda field: present
        linux = mock.Mock(network=network)
        # No count of its processes, unless a test gives it one.
        linux.HasField = lambda field: False
        return mock.Mock(attributes=mock.Mock(id=sandbox_id), linux=linux)

    def test_a_sandbox_s_counters_reach_the_containers_in_it(self):
        self.driver.runtime_stub.ListPodSandboxStats.return_value = mock.Mock(
            stats=[self._sandbox('pod-1')])
        self.driver.runtime_stub.ListContainers.return_value = mock.Mock(
            containers=[mock.Mock(id='c-1', pod_sandbox_id='pod-1'),
                        mock.Mock(id='c-2', pod_sandbox_id='pod-other')])

        found = self.driver._sandbox_networks()

        self.assertEqual(11, found['c-1']['eth0']['rx_bytes'])
        self.assertNotIn('c-2', found)

    def _counted(self, sandbox_id, count):
        sandbox = self._sandbox(sandbox_id)
        sandbox.linux.HasField = lambda field: True
        sandbox.linux.process = mock.Mock(process_count=_value(count))
        return sandbox

    def test_a_sandbox_of_one_container_gives_it_its_process_count(self):
        self.driver.runtime_stub.ListPodSandboxStats.return_value = mock.Mock(
            stats=[self._counted('pod-1', 7), self._counted('pod-2', 9)])
        self.driver.runtime_stub.ListContainers.return_value = mock.Mock(
            containers=[mock.Mock(id='c-1', pod_sandbox_id='pod-1'),
                        mock.Mock(id='c-2', pod_sandbox_id='pod-2'),
                        mock.Mock(id='c-3', pod_sandbox_id='pod-2')])

        _networks, processes = self.driver._sandbox_figures()

        # Two share pod-2's count, and it is neither one's.
        self.assertEqual({'c-1': 7}, processes)

    def test_a_sandbox_without_an_interface_is_left_out(self):
        self.driver.runtime_stub.ListPodSandboxStats.return_value = mock.Mock(
            stats=[self._sandbox('pod-1', present=False)])

        self.assertEqual({}, self.driver._sandbox_networks())

    def test_a_host_that_will_not_answer_costs_only_the_network_figures(self):
        self.driver.runtime_stub.ListPodSandboxStats.side_effect = \
            cri_driver.grpc.RpcError()

        self.driver.runtime_stub.ListPodSandbox.side_effect = (
            grpc.RpcError())
        self.assertEqual({}, self.driver._sandbox_networks())


class SampleCapsulesTest(base.TestCase):
    """A capsule is read as a whole, from its sandbox's own account."""

    def setUp(self):
        super(SampleCapsulesTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()

    def _sandbox(self, pod_id, cpu=True):
        from zun.criapi import api_pb2
        linux = api_pb2.LinuxPodSandboxStats(
            memory=api_pb2.MemoryUsage(
                working_set_bytes=api_pb2.UInt64Value(value=8192)),
            network=api_pb2.NetworkUsage(
                default_interface=api_pb2.NetworkInterfaceUsage(
                    name='eth0',
                    rx_bytes=api_pb2.UInt64Value(value=11),
                    tx_bytes=api_pb2.UInt64Value(value=22))))
        if cpu:
            linux.cpu.CopyFrom(api_pb2.CpuUsage(
                timestamp=1792186233123456789,
                usage_core_nano_seconds=api_pb2.UInt64Value(value=777)))
        return api_pb2.PodSandboxStats(
            attributes=api_pb2.PodSandboxAttributes(id=pod_id), linux=linux)

    def _sample(self, sandboxes, capsules):
        from zun.criapi import api_pb2
        self.driver.runtime_stub.ListPodSandboxStats.return_value = (
            api_pb2.ListPodSandboxStatsResponse(stats=sandboxes))
        return self.driver.sample_capsules({}, capsules)

    def test_the_sandbox_figures_are_the_capsules(self):
        found = self._sample([self._sandbox('pod-1')],
                             [mock.Mock(uuid='cap-1', container_id='pod-1')])

        reading = found['cap-1']
        self.assertEqual(777, reading['cpu']['total_ns'])
        self.assertEqual(8192, reading['memory']['usage'])
        self.assertEqual({'rx_bytes': 11, 'tx_bytes': 22,
                          'rx_packets': None, 'tx_packets': None},
                         reading['networks']['eth0'])
        self.assertEqual('2026-10-16T21:30:33.123456+00:00',
                         reading['timestamp'])

    def test_one_call_for_every_capsule_on_the_host(self):
        self._sample([self._sandbox('pod-1'), self._sandbox('pod-2')],
                     [mock.Mock(uuid='a', container_id='pod-1'),
                      mock.Mock(uuid='b', container_id='pod-2')])

        self.assertEqual(
            1, self.driver.runtime_stub.ListPodSandboxStats.call_count)

    def test_a_sandbox_without_accounting_is_absent_not_zero(self):
        found = self._sample([self._sandbox('pod-1', cpu=False)],
                             [mock.Mock(uuid='cap-1', container_id='pod-1')])

        self.assertEqual({}, found)

    def test_a_sandbox_zun_does_not_own_is_ignored(self):
        found = self._sample([self._sandbox('someone-elses')],
                             [mock.Mock(uuid='cap-1', container_id='pod-1')])

        self.assertEqual({}, found)


class SandboxWithoutItsOwnAccountTest(base.TestCase):
    """Kata's sandbox through containerd: zeros at the sandbox level.

    Measured on the testbed: a running capsule's sandbox reported usage,
    available and working set all 0 while its one container reported a
    working set of 12640256 bytes. Zero would claim the capsule used no
    memory; the containers' sum is what it used.
    """

    def setUp(self):
        super(SandboxWithoutItsOwnAccountTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.driver.runtime_stub = mock.Mock()

    def _sample(self, linux):
        from zun.criapi import api_pb2
        self.driver.runtime_stub.ListPodSandboxStats.return_value = (
            api_pb2.ListPodSandboxStatsResponse(stats=[
                api_pb2.PodSandboxStats(
                    attributes=api_pb2.PodSandboxAttributes(id='pod-1'),
                    linux=linux)]))
        return self.driver.sample_capsules(
            {}, [mock.Mock(uuid='cap-1', container_id='pod-1')])

    def _linux(self, pod_memory=0, container_memory=(12640256,),
               pod_cpu=776113291000, container_cpu=()):
        from zun.criapi import api_pb2
        u = api_pb2.UInt64Value
        linux = api_pb2.LinuxPodSandboxStats(
            memory=api_pb2.MemoryUsage(
                timestamp=1792225873001764752,
                working_set_bytes=u(value=pod_memory),
                available_bytes=u(value=0), usage_bytes=u(value=0)))
        if pod_cpu is not None:
            linux.cpu.CopyFrom(api_pb2.CpuUsage(
                timestamp=1792225873001764752,
                usage_core_nano_seconds=u(value=pod_cpu)))
        for i, mem in enumerate(container_memory):
            stats = linux.containers.add()
            stats.memory.CopyFrom(api_pb2.MemoryUsage(
                working_set_bytes=u(value=mem)))
            if i < len(container_cpu):
                stats.cpu.CopyFrom(api_pb2.CpuUsage(
                    timestamp=1792225873001764752,
                    usage_core_nano_seconds=u(value=container_cpu[i])))
        return linux

    def test_the_containers_stand_in_and_say_so(self):
        reading = self._sample(self._linux(
            container_memory=(12640256, 1000)))['cap-1']

        self.assertEqual(12641256, reading['memory']['usage'])
        self.assertEqual('containers', reading['memory']['basis'])
        self.assertEqual(776113291000, reading['cpu']['total_ns'])
        self.assertEqual('sandbox', reading['cpu']['basis'])

    def test_a_sandbox_that_keeps_its_own_account_is_used(self):
        reading = self._sample(self._linux(pod_memory=50000000))['cap-1']

        self.assertEqual(50000000, reading['memory']['usage'])
        self.assertEqual('sandbox', reading['memory']['basis'])

    def test_no_account_anywhere_is_no_figure_not_zero(self):
        reading = self._sample(self._linux(container_memory=()))['cap-1']

        self.assertNotIn('memory', reading)

    def test_a_stopped_sandbox_is_not_a_reading(self):
        linux = self._linux(pod_memory=0, container_memory=())
        linux.cpu.timestamp = 0

        self.assertEqual({}, self._sample(linux))

    def test_cpu_from_the_containers_when_the_sandbox_has_none(self):
        reading = self._sample(self._linux(
            pod_cpu=None, container_memory=(1, 2),
            container_cpu=(100, 50)))['cap-1']

        self.assertEqual(150, reading['cpu']['total_ns'])
        self.assertEqual('containers', reading['cpu']['basis'])


class OneSandboxThatCannotBeReadTest(base.TestCase):
    """One sandbox must not cost the host every other sandbox's figures.

    containerd answers ListPodSandboxStats for all or none, and cannot load
    the cgroup of a runc sandbox whose parent is a systemd slice: "failed to
    load sandbox cgroup ...: cgroups: invalid group path". Measured on
    production: one runc capsule left every capsule on its node unread. Its
    containers can still be read, one level down.
    """

    class _Refused(grpc.RpcError):
        pass

    def setUp(self):
        super(OneSandboxThatCannotBeReadTest, self).setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        self.stub = self.driver.runtime_stub = mock.Mock()
        self.stub.ListPodSandboxStats.side_effect = self._sandbox_stats
        self.stub.ListContainerStats.side_effect = self._container_stats
        self.stub.ListPodSandbox.return_value = (
            api_pb2.ListPodSandboxResponse(items=[
                api_pb2.PodSandbox(id='kata', state=api_pb2.SANDBOX_READY),
                api_pb2.PodSandbox(id='runc', state=api_pb2.SANDBOX_READY),
                api_pb2.PodSandbox(id='dead',
                                   state=api_pb2.SANDBOX_NOTREADY)]))

    def _sandbox_stats(self, request):
        if request.filter.id != 'kata':
            raise self._Refused()
        linux = api_pb2.LinuxPodSandboxStats(
            cpu=api_pb2.CpuUsage(
                timestamp=1792186233123456789,
                usage_core_nano_seconds=api_pb2.UInt64Value(value=777)),
            memory=api_pb2.MemoryUsage(
                working_set_bytes=api_pb2.UInt64Value(value=8192)),
            network=api_pb2.NetworkUsage(
                default_interface=api_pb2.NetworkInterfaceUsage(
                    name='eth0',
                    rx_bytes=api_pb2.UInt64Value(value=11),
                    tx_bytes=api_pb2.UInt64Value(value=22))))
        return api_pb2.ListPodSandboxStatsResponse(stats=[
            api_pb2.PodSandboxStats(
                attributes=api_pb2.PodSandboxAttributes(id='kata'),
                linux=linux)])

    def _container_stats(self, request):
        if request.filter.pod_sandbox_id != 'runc':
            return api_pb2.ListContainerStatsResponse()
        return api_pb2.ListContainerStatsResponse(stats=[
            api_pb2.ContainerStats(
                attributes=api_pb2.ContainerAttributes(id='exited')),
            self._stat('one', 100, 2048), self._stat('two', 200, 1024)])

    @staticmethod
    def _stat(container_id, cpu_ns, memory):
        return api_pb2.ContainerStats(
            attributes=api_pb2.ContainerAttributes(id=container_id),
            cpu=api_pb2.CpuUsage(
                timestamp=1792186233123456789,
                usage_core_nano_seconds=api_pb2.UInt64Value(value=cpu_ns)),
            memory=api_pb2.MemoryUsage(
                working_set_bytes=api_pb2.UInt64Value(value=memory)))

    def _sample(self):
        return self.driver.sample_capsules({}, [
            mock.Mock(uuid='cap-kata', container_id='kata'),
            mock.Mock(uuid='cap-runc', container_id='runc'),
            mock.Mock(uuid='cap-dead', container_id='dead')])

    def test_the_others_are_still_read_from_their_sandboxes(self):
        reading = self._sample()['cap-kata']

        self.assertEqual(777, reading['cpu']['total_ns'])
        self.assertEqual('sandbox', reading['cpu']['basis'])
        self.assertEqual(11, reading['networks']['eth0']['rx_bytes'])

    def test_it_is_read_from_its_containers_that_run(self):
        reading = self._sample()['cap-runc']

        self.assertEqual(300, reading['cpu']['total_ns'])
        self.assertEqual('containers', reading['cpu']['basis'])
        self.assertEqual(3072, reading['memory']['usage'])
        self.assertTrue(reading['timestamp'])
        self.assertNotIn('networks', reading)

    def test_a_dead_sandbox_is_absent_not_zero(self):
        self.assertNotIn('cap-dead', self._sample())

    def test_a_runtime_that_answers_nothing_loses_only_the_reading(self):
        self.stub.ListPodSandbox.side_effect = self._Refused()

        self.assertEqual({}, self._sample())

    def test_a_sandbox_with_no_level_answering_costs_only_itself(self):
        self.stub.ListContainerStats.side_effect = self._Refused()

        found = self._sample()

        self.assertEqual(['cap-kata'], list(found))

    def test_the_network_figures_of_the_others_are_kept_too(self):
        self.stub.ListContainers.return_value = (
            api_pb2.ListContainersResponse(containers=[
                api_pb2.Container(id='in-kata', pod_sandbox_id='kata')]))

        networks = self.driver._sandbox_networks()

        self.assertEqual(11, networks['in-kata']['eth0']['rx_bytes'])
