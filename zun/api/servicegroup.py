#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from oslo_utils import timeutils

import zun.conf
from zun.db import api as dbapi
from zun import objects

CONF = zun.conf.CONF


class ServiceGroup(object):
    def __init__(self):
        self.service_down_time = CONF.service_down_time

    def service_is_up(self, member):
        if not isinstance(member, objects.ZunService):
            raise TypeError
        if member.forced_down:
            return False

        last_heartbeat = (member.last_seen_up or
                          member.updated_at or member.created_at)
        now = timeutils.utcnow()
        elapsed = timeutils.delta_seconds(last_heartbeat, now)
        is_up = abs(elapsed) <= self.service_down_time
        return is_up


#: What the node of a container is said to be, in the words and spelling of
#: nova's host_status, for who reads both. Two of them differ in when they
#: are said: nova's DOWN is forced_down alone, and here it also takes a time
#: without a heartbeat, [DEFAULT]host_down_after, and ends with the next one,
#: since it is what a container may be made again elsewhere on; and MAINTENANCE does not hide a host nobody hears
#: from.
HOST_UP = 'UP'
HOST_MAINTENANCE = 'MAINTENANCE'
HOST_UNKNOWN = 'UNKNOWN'
HOST_DOWN = 'DOWN'
HOST_NONE = ''


def host_statuses(context, hosts):
    """What each of the hosts is said to be, asked for all at once."""
    return hosts_and_their_heartbeat(context, hosts)[0]


def hosts_and_their_heartbeat(context, hosts):
    """host_statuses(), and the seconds between two heartbeats of them.

    The longest among these hosts: who waits that long has waited for each
    of them. None when one of them has not said, or has no service: a
    number that leaves a host out could be too short for it, and too short
    a wait takes a good host for a failed one. A silent host keeps the
    number it last recorded.
    """
    hosts = {host for host in hosts if host}
    if not hosts:
        return {}, None
    group = ServiceGroup()
    now = None
    said = dict.fromkeys(hosts, HOST_NONE)
    intervals = {}
    for service in objects.ZunService.list_by_hosts(
            context, 'zun-compute', sorted(hosts)):
        intervals[service.host] = service.heartbeat_interval
        if service.fenced and now is None:
            # By the clock that wrote fenced_at, and not by this host's.
            now = dbapi.get_db_utcnow(context)
        if service.fenced and timeutils.delta_seconds(
                service.fenced_at, now) >= CONF.host_down_after:
            status = HOST_DOWN
        elif not group.service_is_up(service):
            status = HOST_UNKNOWN
        elif service.disabled:
            status = HOST_MAINTENANCE
        else:
            status = HOST_UP
        said[service.host] = status
    if len(intervals) < len(hosts) or not all(intervals.values()):
        return said, None
    return said, max(intervals.values())
