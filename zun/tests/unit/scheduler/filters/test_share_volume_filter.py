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

from unittest import mock

from zun.scheduler.filters import share_volume_filter
from zun.tests import base


class ShareVolumeFilterTest(base.TestCase):

    def setUp(self):
        super().setUp()
        self.filter = share_volume_filter.ShareVolumeFilter()

    def _passes(self, labels, runtime=None, share=True):
        host = mock.Mock(labels=labels)
        container = mock.Mock(runtime=runtime)
        return self.filter.host_passes(
            host, container, {'share_volumes': share})

    def test_a_container_with_no_share_goes_anywhere(self):
        self.assertTrue(self._passes(None, share=False))
        self.assertTrue(self.filter.host_passes(
            mock.Mock(labels=None), mock.Mock(runtime=None), {}))

    def test_a_host_that_says_nothing_cannot_mount_one(self):
        self.assertFalse(self._passes(None))
        self.assertFalse(self._passes({}))
        self.assertFalse(self._passes({'share_volume_runtimes': ''}))

    def test_the_runtime_asked_for_has_to_be_one_that_can(self):
        labels = {'share_volume_runtimes': 'kata-clh,kata-qemu',
                  'share_volume_default': 'false'}
        self.assertTrue(self._passes(labels, runtime='kata-qemu'))
        self.assertFalse(self._passes(labels, runtime='runc'))

    def test_with_no_runtime_asked_for_the_default_has_to_be_one(self):
        labels = {'share_volume_runtimes': 'kata-qemu',
                  'share_volume_default': 'false'}
        self.assertFalse(self._passes(labels))
        labels['share_volume_default'] = 'true'
        self.assertTrue(self._passes(labels))
