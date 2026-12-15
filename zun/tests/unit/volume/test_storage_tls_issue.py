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

from unittest import mock

from zun.common import exception
from zun.compute import reasons
from zun.tests import base
from zun.volume import storage_tls


class IssueLogTest(base.TestCase):
    """A certificate not obtained yet is the caller's to report.

    The caller decides whether this failure is news (a create, a first
    rebuild) or the same one again (every sweep for a share that is gone);
    an ERROR from here each time would say it regardless.
    """

    def test_not_obtained_is_a_warning(self):
        with mock.patch.object(storage_tls, '_issue',
                               side_effect=RuntimeError('share gone')), \
                mock.patch.object(storage_tls, 'LOG') as log:
            e = self.assertRaises(exception.VolumeNotPrepared,
                                  storage_tls.issue, None, 'p', 'c')
        self.assertIn(reasons.CERTIFICATE_NOT_OBTAINED, str(e))
        log.error.assert_not_called()
        log.warning.assert_called_once()
