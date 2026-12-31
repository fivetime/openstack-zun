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

"""Host weighers for the filter scheduler.

Upstream Zun has filters only, and a filter is a hard judgement: a host that
does not pass is gone, and an empty result is NoValidHost. What the platform
needs from anti-affinity is SOFT (DESIGN kubezun §4.5): prefer spreading, but
a single-host deployment must still schedule its second replica. A weigher is
an ordering, never a refusal, so the fallback is built into its shape.

This is a seed of Nova's weigher framework, not a port of it: one base class,
a static list of weighers, no config plumbing. The anti-affinity weigher is
platform-default-on because the default it replaces was measured actively
harmful -- first-fit stacked eight capsules, three of them one StatefulSet,
onto one host while two sat empty.

⚠️ Anti-affinity speaks only for capsules carrying an owner label, so for a
long while everything else was still first-fit -- measured again on a
three-node deployment, thirty containers in a row onto one host with two
idle. The spread weigher covers what anti-affinity has no opinion about; the
two are meant to be read together, and a weigher that answers for only some
containers is not a default for all of them.
"""

import random
import zlib

import zun.conf
from zun.scheduler.weights import anti_affinity
from zun.scheduler.weights.anti_affinity import OwnerAntiAffinityWeigher
from zun.scheduler.weights.spread import FreeMemoryWeigher

CONF = zun.conf.CONF


def all_weighers():
    return [OwnerAntiAffinityWeigher(), FreeMemoryWeigher()]


def order_hosts(context, hosts, container):
    """Sort hosts best-first by the sum of all weighers.

    ⚠️ Pure ordering. The claim loop after this still tries hosts in turn, so
    a host this ranks last is still used when every better one cannot claim --
    which is exactly the softness a default-on policy needs.

    Stable sort, so hosts the weighers cannot tell apart keep the order the
    filters produced -- unless told otherwise, see _not_all_the_same_first.
    """
    weighers = all_weighers()
    scored = []
    for host in hosts:
        total = rank = 0.0
        for w in weighers:
            weight = w.weigh(context, host, container)
            total += weight
            if not getattr(w, 'breaks_ties_only', False):
                rank += weight
        scored.append((total, rank, host))
    scored.sort(key=lambda entry: -entry[0])
    owner = (getattr(container, 'labels', None) or {}).get(
        anti_affinity.OWNER_LABEL)
    if owner and isinstance(owner, str):
        scored = _each_of_an_owner_its_own(
            scored, owner, anti_affinity.ahead_of(context, container))
    else:
        scored = _not_all_the_same_first(scored)
    return [host for _total, _rank, host in scored]


def _each_of_an_owner_its_own(scored, owner, ahead):
    """Give the capsules of one owner, weighed together, a host each.

    The pods of a ReplicaSet are made in one moment. Not one of them is
    on a host when the others are weighed, so the count by host says
    nothing to any of them; given a host by chance, as a capsule of no
    owner is, the two of a two-replica Deployment were on one machine
    every other time (testbed, 2026-12-31).

    So not by chance. The hosts are put in the one order all of them see
    -- by what only breaks ties, then by name -- and those of the owner
    that were made before this one and have no host yet are placed first,
    in thought: each on the host that then carries the fewest of the
    owner, the earlier in that order where several do. This one takes the
    host that carries the fewest after that. Counting only those that
    have a host, the third of four took the empty host that the second,
    still waiting, was about to take (testbed: three and one).

    Where the order begins is the owner's own, one of the best few
    (host_subset_size) as chance would have had it, so that many owners
    made together do not all begin on the best host.
    """
    if not scored:
        return scored
    order = sorted(scored, key=lambda entry: (-(entry[0] - entry[1]),
                                              str(entry[2].hostname)))
    begin = zlib.crc32(owner.encode('utf-8', 'replace')) % min(
        max(1, CONF.scheduler.host_subset_size), len(order))
    order = order[begin:] + order[:begin]
    # What ranks is the count of the owner there, negated.
    carries = [-entry[1] for entry in order]

    def fewest():
        return min(range(len(order)), key=lambda i: (carries[i], i))

    for _ in range(ahead):
        carries[fewest()] += 1
    chosen = order[fewest()]
    return [chosen] + [entry for entry in scored if entry is not chosen]


def _not_all_the_same_first(scored):
    """Let requests weighed at one moment differ in the host they try first.

    A host is chosen here and claimed afterwards. Requests that arrive
    together read the same numbers, agree on the best host and all claim it:
    in production three batches of four containers made at once went whole
    to one node each, while four made seconds apart spread over two.

    Nova's two answers, under nova's names and with nova's defaults, which
    change nothing. What is added to them: the first host is only ever one
    that the weighers which rank -- not merely break ties -- put level with
    the best, so a host already carrying an owner's capsule is not chosen
    by chance over one that carries none.
    """
    if not scored:
        return scored
    if CONF.scheduler.shuffle_best_same_weighed_hosts:
        best = [entry for entry in scored if entry[0] == scored[0][0]]
        random.shuffle(best)
        scored = best + scored[len(best):]
    level = [entry for entry in scored[:CONF.scheduler.host_subset_size]
             if entry[1] == scored[0][1]]
    chosen = level[random.randrange(len(level))]
    return [chosen] + [entry for entry in scored if entry is not chosen]
