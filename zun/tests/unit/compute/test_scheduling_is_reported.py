# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

from unittest import mock

from zun.compute import compute_node_tracker
from zun.tests import base


class TestSchedulingIsReported(base.TestCase):
    """Whether a host is scheduled to reaches placement when it changes.

    Placement is otherwise written only when what the node has changes,
    which on a quiet host is never.
    """

    def setUp(self):
        super().setUp()
        self.tracker = compute_node_tracker.ComputeNodeTracker.__new__(
            compute_node_tracker.ComputeNodeTracker)
        self.tracker.host = 'testhost'
        self.tracker.compute_node = mock.Mock()

    def _report(self, disabled, placement=None):
        service = mock.Mock(disabled=disabled)
        with mock.patch.object(compute_node_tracker.objects.ZunService,
                               'get_by_host_and_binary',
                               return_value=service), \
                mock.patch.object(self.tracker, '_update_to_placement',
                                  side_effect=placement) as wrote:
            self.tracker.report_scheduling(self.context)
        return wrote

    def test_written_when_it_changes_and_not_otherwise(self):
        self.assertEqual(1, self._report(True).call_count)
        self.assertEqual(0, self._report(True).call_count)
        self.assertEqual(1, self._report(False).call_count)

    def test_not_written_is_tried_again(self):
        self.assertRaises(RuntimeError, self._report, True,
                          RuntimeError('placement'))
        self.assertEqual(1, self._report(True).call_count)

    def test_nothing_before_the_node_is_known(self):
        self.tracker.compute_node = None
        self.assertEqual(0, self._report(True).call_count)
