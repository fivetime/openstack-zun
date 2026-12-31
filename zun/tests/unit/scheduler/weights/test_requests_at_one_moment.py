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

        firsts = set()
        for owner in range(40):
            owned = _container({anti_affinity.OWNER_LABEL: 'sts-%d' % owner})
            firsts.add(weights.order_hosts(ctx, list(self.hosts),
                                           owned)[0].hostname)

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


class TestReplicasMadeAtOneMoment(base.TestCase):
    """The capsules of one owner, weighed before any of them is placed.

    A ReplicaSet makes its pods together. Each request counted none of
    its owner on any host, each was given a host by chance, and half the
    two-replica Deployments had both on one machine (testbed,
    2026-12-31). What no request can count, each can still see: those
    of its owner that were made before it and have no host yet. So many
    hosts down the same list it goes.
    """

    OWNER = {anti_affinity.OWNER_LABEL: 'rs-1'}

    def setUp(self):
        super(TestReplicasMadeAtOneMoment, self).setUp()
        CONF.set_override('host_subset_size', 2, group='scheduler')
        CONF.set_override('shuffle_best_same_weighed_hosts', True,
                          group='scheduler')
        self.hosts = [_host('a'), _host('b'), _host('c')]
        self.now = anti_affinity.timeutils.utcnow()
        self.rows = []
        patcher = mock.patch.object(anti_affinity.objects.Capsule, 'list',
                                    side_effect=lambda ctx: self.rows)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _capsule(self, id, host=None, labels=None, status='Creating',
                 age=1):
        capsule = mock.Mock(
            id=id, host=host, status=status,
            labels=self.OWNER if labels is None else labels,
            created_at=self.now - anti_affinity.datetime.timedelta(
                seconds=age))
        self.rows.append(capsule)
        return capsule

    def _first(self, capsule):
        return weights.order_hosts(zun_context.get_admin_context(),
                                   list(self.hosts), capsule)[0].hostname

    def test_two_made_together_go_to_two_hosts_every_time(self):
        one, two = self._capsule(5), self._capsule(6)

        for _ in range(50):
            self.assertNotEqual(self._first(one), self._first(two))

    def test_three_made_together_go_to_three(self):
        made = [self._capsule(id) for id in (5, 6, 7)]

        self.assertEqual({'a', 'b', 'c'}, {self._first(c) for c in made})

    def test_more_than_there_are_hosts_go_round(self):
        made = [self._capsule(id) for id in range(5, 11)]

        firsts = [self._first(c) for c in made]

        self.assertEqual({2}, {firsts.count(name) for name in 'abc'})

    def test_one_that_has_its_host_is_counted_there_and_not_twice(self):
        self._capsule(5, host='a')
        two = self._capsule(6)

        for _ in range(50):
            self.assertIn(self._first(two), ('b', 'c'))

    def test_those_of_another_owner_are_not_ahead_of_it(self):
        alone = self._capsule(9)
        with_others = self._first(alone)
        for id in range(1, 9):
            self._capsule(id, labels={anti_affinity.OWNER_LABEL: 'rs-2'})

        self.assertEqual(with_others, self._first(alone))

    def test_one_that_failed_or_was_left_long_ago_is_not_ahead(self):
        alone = self._capsule(9)
        first = self._first(alone)
        self._capsule(1, status='Error')
        self._capsule(2, age=3600)

        self.assertEqual(first, self._first(alone))

    def test_with_one_placed_and_one_waiting_the_third_is_not_with_it(self):
        """Four replicas, three on one host and one on the other (testbed).

        The one that waits will take the host that carries none; the
        third is to count it there, not to take that host as well.
        """
        self.hosts = [_host('a'), _host('b')]
        self.hosts = [_host('a'), _host('b'), _host('c')]
        self._capsule(5, host='a')
        waiting, third = self._capsule(6), self._capsule(7)

        for _ in range(20):
            taken = self._first(waiting)
            self.assertIn(taken, ('b', 'c'))
            self.assertEqual({'a', 'b', 'c'},
                             {'a', taken, self._first(third)})

    def test_four_end_two_and_two_whoever_has_its_host_by_then(self):
        import itertools
        self.hosts = [_host('a'), _host('b')]
        for placed_by_then in itertools.product((True, False), repeat=3):
            self.rows = []
            made = [self._capsule(id) for id in (5, 6, 7, 8)]
            chosen = []
            for index, capsule in enumerate(made):
                # Each is weighed with those before it placed or not yet.
                for earlier, has in zip(made[:index], placed_by_then):
                    earlier.host = chosen[made.index(earlier)] if has else None
                chosen.append(self._first(capsule))
            self.assertEqual(['a', 'a', 'b', 'b'], sorted(chosen),
                             placed_by_then)

    def test_owners_made_together_do_not_all_begin_on_one_host(self):
        """What choosing among the best few is for, kept."""
        firsts = set()
        for owner in range(40):
            self.rows = []
            firsts.add(self._first(self._capsule(
                5, labels={anti_affinity.OWNER_LABEL: 'rs-%d' % owner})))

        self.assertEqual(2, len(firsts))

    def test_a_capsule_of_no_owner_is_given_its_host_as_before(self):
        self._capsule(5)
        self.assertEqual({'a', 'b', 'c'}, _firsts(self.hosts))
