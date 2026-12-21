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

from zun.container.cri import healthcheck
from zun.tests import base


class TestCommand(base.BaseTestCase):

    def test_a_string_is_run_by_a_shell(self):
        self.assertEqual(['/bin/sh', '-c', 'test -f /ok'],
                         healthcheck.command({'test': 'test -f /ok'}))

    def test_cmd_shell_is_run_by_a_shell(self):
        self.assertEqual(
            ['/bin/sh', '-c', 'test -f /ok'],
            healthcheck.command({'test': ['CMD-SHELL', 'test -f /ok']}))

    def test_cmd_is_run_as_it_is(self):
        self.assertEqual(
            ['test', '-f', '/ok'],
            healthcheck.command({'test': ['CMD', 'test', '-f', '/ok']}))

    def test_none_and_disable_and_no_test_are_no_check(self):
        self.assertIsNone(healthcheck.command({'test': ['NONE']}))
        self.assertIsNone(healthcheck.command(
            {'test': 'true', 'disable': True}))
        self.assertIsNone(healthcheck.command({'k8s_probes': {}}))
        self.assertIsNone(healthcheck.command(None))


class TestVerdict(base.BaseTestCase):

    SPEC = {'test': 'true', 'retries': 2, 'start_period': 10}

    def test_a_pass_is_healthy_and_ends_the_streak(self):
        self.assertEqual(('healthy', 0), healthcheck.verdict(
            self.SPEC, 'unhealthy', 5, 0, since_start=100))

    def test_failures_turn_unhealthy_at_retries(self):
        self.assertEqual(('healthy', 1), healthcheck.verdict(
            self.SPEC, 'healthy', 0, 1, since_start=100))
        self.assertEqual(('unhealthy', 2), healthcheck.verdict(
            self.SPEC, 'healthy', 1, 1, since_start=100))

    def test_a_failure_while_it_starts_is_not_counted(self):
        self.assertEqual(('starting', 0), healthcheck.verdict(
            self.SPEC, 'starting', 0, 1, since_start=3))

    def test_a_failure_after_the_start_period_is_counted(self):
        self.assertEqual(('starting', 1), healthcheck.verdict(
            self.SPEC, 'starting', 0, 1, since_start=11))
        self.assertEqual(('unhealthy', 2), healthcheck.verdict(
            self.SPEC, 'starting', 1, -1, since_start=12))

    def test_three_retries_when_none_is_said(self):
        self.assertEqual(('starting', 2), healthcheck.verdict(
            {'test': 'true'}, 'starting', 1, 1, since_start=1))
        self.assertEqual(('unhealthy', 3), healthcheck.verdict(
            {'test': 'true'}, 'starting', 2, 1, since_start=1))


class TestLog(base.BaseTestCase):

    def test_the_last_five_are_kept_and_output_is_bounded(self):
        log = []
        for i in range(7):
            log = healthcheck.logged(log, 's%d' % i, 'e%d' % i, i,
                                     b'x' * 10000)
        self.assertEqual(5, len(log))
        self.assertEqual('s2', log[0]['start'])
        self.assertEqual(6, log[-1]['exit_code'])
        self.assertEqual(healthcheck.OUTPUT_KEPT, len(log[-1]['output']))

    def test_times(self):
        spec = {'test': 'true', 'interval': 7, 'timeout': 4}
        self.assertEqual(7, healthcheck.interval(spec))
        self.assertEqual(4, healthcheck.timeout(spec))
        self.assertEqual(30, healthcheck.interval({'test': 'true'}))
        self.assertEqual(30, healthcheck.timeout({'test': 'true'}))
