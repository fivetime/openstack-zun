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

"""A pod's own addresses, in what its containers are started with.

A pod may put its address in a variable (`status.podIP`), and name that
variable in another, a command or an argument. Its address is not known
when the capsule is asked for, so who asks writes a mark it made up where
the address goes, and says which mark stands for what; the marks are
filled here, once the sandbox has its addresses and before a container is
made. The record keeps the marks: a member made again is filled again.

Only what a container is started with: the variables' values, the command
and its arguments. Probes and hooks are left as given, as the kubelet
leaves them.
"""

from zun.common import exception
from zun.common.i18n import _

#: What a mark may stand for: the pod's first address, or all of them.
POD_IP = 'podIP'
POD_IPS = 'podIPs'
KINDS = (POD_IP, POD_IPS)


def pod_addresses(addresses):
    """The addresses a pod is said to have, in the order they are said.

    The networks by name, of each the first address of a family, IPv4
    before IPv6. ⚠️ The same as who made the capsule works out for the
    pod's status (kubezun's zun.PodAddresses): the two have to agree, or
    a pod advertises one address and is reached at another.
    """
    first = {}
    for network in sorted(addresses or {}):
        for address in addresses[network] or []:
            if not address.get('addr'):
                continue
            first.setdefault(address.get('version'), address['addr'])
    return [first[version] for version in (4, 6) if version in first]


def values(marks, addresses):
    """{mark: the text it is filled with}, for the capsule's addresses."""
    found = pod_addresses(addresses)
    if not found:
        # Started with the marks in place, it would advertise 32 letters.
        raise exception.ZunException(_(
            'The capsule has no address to give its containers yet.'))
    said = {}
    for mark, kind in marks.items():
        said[mark] = ','.join(found) if kind == POD_IPS else found[0]
    return said


def fill(text, said):
    """The text with every mark in it filled."""
    for mark, value in said.items():
        if mark in text:
            text = text.replace(mark, value)
    return text
