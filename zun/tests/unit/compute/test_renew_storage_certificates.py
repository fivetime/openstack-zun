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

import datetime
from unittest import mock

from zun.common import exception
from zun.compute import manager
import zun.conf
from zun import objects
from zun.tests.unit.db import base
from zun.tests.unit.db import utils


class RenewStorageCertificatesTest(base.DbTestCase):
    """The look that keeps the VMs' storage certificates from running out."""

    def setUp(self):
        super().setUp()
        zun.conf.CONF.set_override('container_driver', 'fake')
        zun.conf.CONF.set_override('storage_tls', True, group='volume')
        with mock.patch(
                'zun.scheduler.client.report.SchedulerReportClient'):
            self.manager = manager.Manager()
        # ⚠️ Two drivers, as where containers are docker's and capsules
        # the CRI's: only the second knows of certificates.
        self.manager.driver = mock.Mock(spec=[])
        self.manager.capsule_driver = mock.Mock()
        self.capsule = objects.Capsule(
            self.context, **utils.get_test_container())
        p = mock.patch.object(objects.Capsule, 'list_by_host',
                              return_value=[self.capsule])
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(manager.LOG, 'info')
        self.info = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(manager.LOG, 'error')
        self.error = p.start()
        self.addCleanup(p.stop)

    def _said(self):
        lines = [c.args[0] % c.args[1] for c in self.info.call_args_list
                 if c.args[0].startswith('Storage certificates:')]
        self.assertEqual(1, len(lines), self.info.call_args_list)
        return lines[0]

    def test_the_driver_of_capsules_is_the_one_asked(self):
        """Asked of the driver of containers, nothing was ever renewed
        where that is docker: no error, no line, mounts gone in 90 days.
        """
        renew = self.manager.capsule_driver.renew_share_certificate
        renew.return_value = datetime.timedelta(days=75)

        self.manager.renew_storage_certificates(self.context)

        renew.assert_called_once_with(self.capsule)
        self.assertEqual('Storage certificates: 1 good, the first runs out '
                         'in 75 days; 0 not renewed', self._said())

    def test_a_look_that_found_none_says_so(self):
        """Whoever watches tells a node with nothing to renew from one
        that does not look by this line being there.
        """
        self.manager.capsule_driver.renew_share_certificate.\
            return_value = None

        self.manager.renew_storage_certificates(self.context)

        self.assertEqual('Storage certificates: 0 good, the first runs out '
                         'in - days; 0 not renewed', self._said())

    def test_one_not_renewed_is_counted_and_said(self):
        self.manager.capsule_driver.renew_share_certificate.\
            side_effect = exception.ZunException('was not renewed: no')

        self.manager.renew_storage_certificates(self.context)

        self.assertEqual('Storage certificates: 0 good, the first runs out '
                         'in - days; 1 not renewed', self._said())
        self.error.assert_called_once()

    def test_nothing_is_said_where_certificates_are_not_in_use(self):
        zun.conf.CONF.set_override('storage_tls', False, group='volume')

        self.manager.renew_storage_certificates(self.context)

        self.manager.capsule_driver.renew_share_certificate.\
            assert_not_called()
        self.assertEqual([], self.info.call_args_list)

    def test_a_driver_that_knows_no_certificates_is_left_alone(self):
        self.manager.capsule_driver = mock.Mock(spec=[])

        self.manager.renew_storage_certificates(self.context)

        self.assertEqual([], self.info.call_args_list)
