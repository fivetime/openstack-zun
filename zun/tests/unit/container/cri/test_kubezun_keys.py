#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
#    implied. See the License for the specific language governing
#    permissions and limitations under the License.

"""The keys kubezun writes on a capsule and this reads, letter by letter.

Neither side can tell when they differ: a capsule goes without its resolver,
its replicas gather on one host, and nothing says why.
"""

from unittest import mock

from zun.container.cri import driver
from zun.network import neutron
from zun.scheduler.weights import anti_affinity
from zun.tests import base


class TestKubezunKeys(base.BaseTestCase):

    def test_resolver(self):
        self.assertEqual('kubezun.kubezoo.io/dns-searches',
                         driver.DNS_SEARCHES_ANNOTATION)
        self.assertEqual('kubezun.kubezoo.io/dns-nameservers',
                         driver.DNS_SERVERS_ANNOTATION)

    def test_owner(self):
        self.assertEqual('kubezun.kubezoo.io/owner-uid',
                         anti_affinity.OWNER_LABEL)

    def test_the_pod_a_port_is_for(self):
        capsule = mock.Mock(labels={
            'kubezun.kubezoo.io/pod-namespace': 'ns',
            'kubezun.kubezoo.io/pod-name': 'web-0'})
        self.assertEqual('managed-by:kubezun ns/web-0',
                         neutron._managed_by(capsule))
