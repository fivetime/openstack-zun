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

"""What is asked of the zun-nri plugin, and whether it is there to be asked.

The runtime interface has no field for a limit on the number of processes,
the size of /dev/shm, resource limits, in-memory mounts or an init process.
The runtime does let a plugin change a container's specification as it is
made (NRI), and contrib/zun-nri is one that puts these in. This driver
writes what was asked for as annotations on the container; the plugin reads
them and writes back, into the specification, the names of what it did.

⚠️ Nothing makes the runtime wait for a plugin that is not there: without
it the annotations are words nobody reads and the container starts without
what it asked for. So the options are accepted only where the plugin holds
its state file, and a container is kept only if its specification says the
plugin saw it.
"""

import fcntl
import json

from oslo_log import log as logging
from oslo_utils import units

import zun.conf

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

PREFIX = 'zun.openstack.org/nri.'
#: Where the plugin writes, into the specification, the names of what it
#: did: comma separated, in the order of OPTIONS.
APPLIED = PREFIX + 'applied'

#: The create options carried this way: the field, the name the plugin
#: knows it by and the docker option it comes from, in the order the plugin
#: lists what it applied.
OPTIONS = (
    ('init', 'init', '--init'),
    ('pids_limit', 'pids-limit', '--pids-limit'),
    ('shm_size', 'shm-size', '--shm-size'),
    ('tmpfs', 'tmpfs', '--tmpfs'),
    ('ulimits', 'ulimits', '--ulimit'),
)


def _value(container, field):
    """A create option's value, or None when it was not asked for.

    Typed rather than truthy: an object that does not carry the field at
    all (a stand-in, a capsule member built before it existed) asks for
    nothing.
    """
    value = getattr(container, field, None)
    if isinstance(value, bool):
        return value if value else None
    if isinstance(value, (list, tuple, dict)):
        return value or None
    if isinstance(value, int):
        return value if value > 0 else None
    return None


def _asked(container):
    return [(field, feature, option, _value(container, field))
            for field, feature, option in OPTIONS
            if _value(container, field) is not None]


def features(container):
    """The plugin's names for what this container asks of it."""
    return [feature for _f, feature, _o, _v in _asked(container)]


def annotations(container):
    """What this container asks of the plugin, as the plugin reads it."""
    written = {}
    for field, feature, _option, value in _asked(container):
        if field == 'init':
            value = 'true'
        elif field == 'shm_size':
            # In MiB, as the docker driver takes it.
            value = str(value * units.Mi)
        elif field == 'pids_limit':
            value = str(value)
        elif field == 'ulimits':
            value = json.dumps([{'name': u['name'], 'soft': int(u['soft']),
                                 'hard': int(u['hard'])} for u in value])
        else:
            value = json.dumps(dict(value))
        written[PREFIX + feature] = value
    return written


def offered():
    """What the plugin on this node offers; nothing where it is not running.

    The plugin holds a lock on its state file for as long as it is
    registered with the runtime. The lock is what is asked about, not the
    file: a plugin that died leaves the file and not the lock.
    """
    try:
        with open(CONF.cri_nri_state_file) as state:
            try:
                fcntl.flock(state, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return frozenset(json.load(state)['features'])
            # Nobody holds it. Closing the file lets go of what was taken.
            return frozenset()
    except (OSError, ValueError, KeyError, TypeError) as e:
        LOG.debug('No zun-nri plugin found at %s: %s',
                  CONF.cri_nri_state_file, e)
        return frozenset()


def missing(container, runtime):
    """What this container asks for that would not be applied here.

    As (field, docker option) pairs. Either the plugin does not offer it,
    or the runtime is one that is known to drop it after the plugin has
    put it in.
    """
    asked = _asked(container)
    if not asked:
        return []
    there = offered()
    dropped = set()
    if runtime in CONF.runtimes_dropping_pids_limit:
        dropped.add('pids_limit')
    if runtime in CONF.runtimes_dropping_shm_size:
        dropped.add('shm_size')
    return [(field, option) for field, feature, option, _v in asked
            if feature not in there or field in dropped]
