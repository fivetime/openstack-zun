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

"""A capsule that has given back what it held says so to whoever asks.

A capsule that finished and will not run again is released: its VM,
volumes, addresses and quota go, and the record stays to be read. The
mark of it is the capsule's status_detail, and the API did not show the
field: a caller that keeps a finished capsule only while it is released
could not tell, and went on deleting each an hour after it ended
(kubezun on the testbed, 2026-12-24).
"""

from unittest import mock

from zun.api.controllers.v1.views import capsules_view
from zun.common import consts
from zun.tests import base


class TestWhatACapsuleShows(base.TestCase):

    def _shown(self, **fields):
        capsule = mock.Mock(init_containers=[], containers=[], host=None)
        capsule.as_dict.return_value = dict(
            {'uuid': 'u', 'status': consts.STOPPED}, **fields)
        context = mock.Mock()
        context.can.return_value = True
        return capsules_view.format_capsule('http://zun', capsule, context)

    def test_released_is_shown(self):
        shown = self._shown(status_detail=consts.CAPSULE_RELEASED)
        self.assertEqual(consts.CAPSULE_RELEASED, shown['status_detail'])

    def test_one_not_released_shows_nothing_there(self):
        shown = self._shown(status_detail=None)
        self.assertIn('status_detail', shown)
        self.assertIsNone(shown['status_detail'])
