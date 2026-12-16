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

"""What a probe's failures leave behind for whoever reports them.

kubelet records an event for every failed probe, with what the probe said,
and another when a probe has a container restarted. Whoever reports a
capsule as a pod needs the same: a running total that neither a success
nor a restart clears, the last failure's output as kubelet would have it,
when that was, and which probe a restart was for.
"""

import json
from unittest import mock

import grpc

from zun.common import exception
from zun.container.cri import driver as cri_driver
from zun.tests import base


class _RpcError(grpc.RpcError):

    def __init__(self, code, details):
        super().__init__(details)
        self._code = code
        self._details = details

    def code(self):
        return self._code

    def details(self):
        return self._details


def _container(probes, state=None):
    return mock.Mock(
        uuid='member-1', container_id='cid', started_at=None,
        created_at=None,
        healthcheck={'k8s_probes': probes,
                     'k8s_probe_state': dict(state or {})})


def _state(container):
    return container.healthcheck['k8s_probe_state']


class ProbeHistoryTest(base.TestCase):

    def setUp(self):
        super().setUp()
        self.driver = cri_driver.CriDriver.__new__(cri_driver.CriDriver)
        p = mock.patch.object(self.driver, '_exec_in_container',
                              return_value=(1, b'out\n', b'err\n'))
        self.exec = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(self.driver, '_restart_for_probe',
                              return_value=True)
        self.restart = p.start()
        self.addCleanup(p.stop)
        self.capsule = mock.Mock(uuid='capsule-1')

    def _check(self, container):
        return self.driver._check_probes(self.context, self.capsule,
                                         container)

    def test_a_failure_keeps_its_output_as_kubelet_has_it(self):
        container = _container({'readinessProbe': {
            'exec': {'command': ['check']}}})
        with mock.patch.object(cri_driver.time, 'time', return_value=1000.0):
            self._check(container)
        state = _state(container)
        self.assertEqual(1, state['readiness_failed_total'])
        # stdout then stderr, the order kubelet joins them in.
        self.assertEqual('out\nerr\n', state['readiness_last_output'])
        self.assertFalse(state['readiness_last_errored'])
        self.assertEqual(1000.0, state['readiness_last_failed_at'])

    def test_the_output_is_cut_where_kubelet_cuts_it(self):
        self.exec.return_value = (1, b'a' * 8000, b'b' * 8000)
        container = _container({'readinessProbe': {
            'exec': {'command': ['check']}}})
        self._check(container)
        output = _state(container)['readiness_last_output']
        self.assertEqual(10 * 1024, len(output))
        self.assertTrue(output.endswith('b'))

    def test_a_success_does_not_clear_the_total(self):
        container = _container(
            {'readinessProbe': {'exec': {'command': ['check']}}},
            {'readiness_failed_total': 4, 'readiness_failures': 2,
             'readiness_last_output': 'down'})
        self.exec.return_value = (0, b'fine', b'')
        self._check(container)
        state = _state(container)
        self.assertEqual(0, state['readiness_failures'])
        self.assertEqual(4, state['readiness_failed_total'])
        self.assertEqual('down', state['readiness_last_output'])

    def test_a_probe_that_could_not_run_is_told_apart(self):
        self.exec.side_effect = _RpcError(grpc.StatusCode.NOT_FOUND,
                                          'container is not running')
        container = _container({'readinessProbe': {
            'exec': {'command': ['check']}}})
        self._check(container)
        state = _state(container)
        self.assertTrue(state['readiness_last_errored'])
        self.assertEqual(
            'rpc error: code = NotFound desc = container is not running',
            state['readiness_last_output'])

    def test_a_timeout_is_a_failure_in_kubelet_words(self):
        self.exec.side_effect = _RpcError(grpc.StatusCode.DEADLINE_EXCEEDED,
                                          'timeout 8s exceeded')
        container = _container({'readinessProbe': {
            'exec': {'command': ['sh', '-c', 'sleep 9']},
            'timeoutSeconds': 90}})
        self._check(container)
        state = _state(container)
        self.assertFalse(state['readiness_last_errored'])
        self.assertEqual(
            'command timed out: "sh -c sleep 9" timed out after 1m30s',
            state['readiness_last_output'])

    def test_our_own_deadline_is_a_timeout_too(self):
        self.exec.side_effect = exception.Invalid('did not finish')
        container = _container({'readinessProbe': {
            'exec': {'command': ['check']}}})
        self._check(container)
        state = _state(container)
        self.assertFalse(state['readiness_last_errored'])
        self.assertEqual('command timed out: "check" timed out after 1s',
                         state['readiness_last_output'])

    def test_a_liveness_restart_keeps_the_history_and_says_why(self):
        container = _container(
            {'livenessProbe': {'exec': {'command': ['check']},
                               'failureThreshold': 1}},
            {'restarts': 2, 'liveness_failed_total': 5,
             'readiness_failed_total': 7})
        self._check(container)
        state = _state(container)
        self.restart.assert_called_once()
        self.assertEqual(6, state['liveness_failed_total'])
        self.assertEqual(7, state['readiness_failed_total'])
        self.assertEqual('out\nerr\n', state['liveness_last_output'])
        self.assertEqual('liveness', state['last_restart_probe'])
        self.assertNotIn('liveness_failures', state)

    def test_a_startup_restart_says_so(self):
        container = _container({'startupProbe': {
            'exec': {'command': ['check']}, 'failureThreshold': 1}})
        self._check(container)
        state = _state(container)
        self.assertEqual('startup', state['last_restart_probe'])
        self.assertEqual(1, state['startup_failed_total'])
        self.assertNotIn('startup_failures', state)

    def test_a_restart_for_another_reason_drops_the_probe(self):
        state = {'restarts': 1, 'last_restart_probe': 'liveness',
                 'liveness_failed_total': 3}
        member = mock.Mock(container_id='cid',
                           healthcheck={'k8s_probe_state': state})
        self.driver.runtime_stub = mock.Mock()
        with mock.patch.object(self.driver, '_remove_container'):
            self.driver._discard_for_retry(member)
        kept = _state(member)
        self.assertEqual(2, kept['restarts'])
        self.assertEqual(3, kept['liveness_failed_total'])
        self.assertNotIn('last_restart_probe', kept)

    def test_a_sidecar_whose_startup_probe_gave_up_says_so(self):
        member = mock.Mock(container_id='cid', healthcheck={
            'k8s_probes': {'startupProbe': {'failureThreshold': 1}},
            'k8s_probe_state': {'startup_failures': 1,
                                'startup_failed_total': 1}})
        self.driver.runtime_stub = mock.Mock()
        with mock.patch.object(self.driver, '_remove_container'):
            self.driver._discard_for_retry(
                member, self.driver._gave_up_probe(member))
        kept = _state(member)
        self.assertEqual('startup', kept['last_restart_probe'])
        self.assertEqual(1, kept['startup_failed_total'])
        self.assertNotIn('startup_failures', kept)


class GoDurationTest(base.TestCase):

    def test_reads_as_go_prints_it(self):
        for seconds, text in ((1, '1s'), (59, '59s'), (60, '1m0s'),
                              (90, '1m30s'), (3600, '1h0m0s'),
                              (3725, '1h2m5s'), (0, '0s')):
            self.assertEqual(text, cri_driver._go_duration(seconds))


class BoundedOutputTest(base.TestCase):

    def test_ascii_is_kept_whole(self):
        text = 'a' * (10 * 1024)
        self.assertEqual(text, cri_driver._bounded_output(text))

    def test_what_json_escapes_is_cut_to_fit_the_row(self):
        # Three of these, one per probe kind, must fit a 64 KiB TEXT column
        # with the probe definitions beside them; escaped, each is 6 bytes.
        text = '中' * 3413
        cut = cri_driver._bounded_output(text)
        self.assertLessEqual(len(json.dumps(cut)),
                             cri_driver.PROBE_OUTPUT_STORED_MAX)
        self.assertTrue(text.startswith(cut))
        self.assertGreater(len(cut), 2000)
