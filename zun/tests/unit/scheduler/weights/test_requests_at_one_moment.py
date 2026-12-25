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

"""Requests that arrive at one moment need not all pick one host.

A host is chosen first and claimed after, so requests weighed in the same
instant read the same numbers and agree on the best host. Production,
2026-12-25: three batches of four containers made at once, each batch
whole on one node, while four made seconds apart spread over two.

Nova's answer, and its option names: choose at random among the best few
(host_subset_size), and among hosts of exactly the best weight
(shuffle_best_same_weighed_hosts). Both off by default, as there.
"""

from unittest import mock

from zun.common import context as zun_context
import zun.conf
from zun.scheduler import weights
from zun.scheduler.weights import anti_affinity
from zun.tests import base

CONF = zun.conf.CONF


def _host(name, free=1000):
    return mock.Mock(hostname=name, mem_total=1000, mem_free=free,
                     live_memory=None)


def _container(labels=None):
    return mock.Mock(labels=labels or {})


def _firsts(hosts, container=None, times=200):
    container = container or _container()
    return {weights.order_hosts(mock.Mock(), list(hosts),
                                container)[0].hostname
            for _ in range(times)}


class TestTheBestFew(base.TestCase):

    def setUp(self):
        super(TestTheBestFew, self).setUp()
        self.hosts = [_host('a', 900), _host('b', 800), _host('c', 700),
                      _host('d', 100)]

    def test_left_alone_the_best_host_is_first_every_time(self):
        self.assertEqual({'a'}, _firsts(self.hosts))

    def test_the_first_is_any_of_the_best_few(self):
        CONF.set_override('host_subset_size', 3, group='scheduler')

        self.assertEqual({'a', 'b', 'c'}, _firsts(self.hosts))

    def test_the_others_keep_their_order_behind_it(self):
        CONF.set_override('host_subset_size', 3, group='scheduler')

        for _ in range(50):
            ordered = [h.hostname for h in weights.order_hosts(
                mock.Mock(), list(self.hosts), _container())]
            rest = [n for n in 'abcd' if n != ordered[0]]
            self.assertEqual(rest, ordered[1:])

    def test_more_than_there_are_is_all_of_them(self):
        CONF.set_override('host_subset_size', 10, group='scheduler')

        self.assertEqual({'a', 'b', 'c', 'd'}, _firsts(self.hosts))

    def test_a_host_already_carrying_the_owner_is_not_among_them(self):
        """Spreading an owner's capsules is not what gets diced away.

        Free memory only breaks ties among hosts the owner's count ranks
        alike; a host one capsule behind is a different rank, however few
        hosts are ahead of it.
        """
        CONF.set_override('host_subset_size', 4, group='scheduler')
        owned = _container({anti_affinity.OWNER_LABEL: 'sts-1'})
        ctx = zun_context.get_admin_context()
        ctx._knaas_owner_counts = {'a': 1, 'b': 1}

        firsts = {weights.order_hosts(ctx, list(self.hosts),
                                      owned)[0].hostname
                  for _ in range(200)}

        self.assertEqual({'c', 'd'}, firsts)


class TestHostsOfTheSameBestWeight(base.TestCase):

    def setUp(self):
        super(TestHostsOfTheSameBestWeight, self).setUp()
        self.hosts = [_host('a', 900), _host('b', 900), _host('c', 900),
                      _host('d', 100)]

    def test_left_alone_they_keep_the_order_they_came_in(self):
        self.assertEqual({'a'}, _firsts(self.hosts))

    def test_shuffled_any_of_them_is_first_and_no_other(self):
        CONF.set_override('shuffle_best_same_weighed_hosts', True,
                          group='scheduler')

        self.assertEqual({'a', 'b', 'c'}, _firsts(self.hosts))

    def test_shuffled_a_single_best_host_stays_first(self):
        CONF.set_override('shuffle_best_same_weighed_hosts', True,
                          group='scheduler')
        hosts = [_host('a', 950)] + self.hosts[1:]

        self.assertEqual({'a'}, _firsts(hosts))
