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

"""Which compute node this machine is, kept on the machine itself.

The records know a host by its name and by nothing else. A machine that
comes up under a name another has taken, or under a new name of its own,
or pointed at the database of another cloud, finds records that are not
about it -- and this service acts on records: at start it removes from the
runtime whatever they do not put here. Told the wrong records it would
remove every container the machine runs.

So the uuid of the compute node record is written beside the service's
state the first time the two meet, and compared at every start after. A
machine that kept its disk kept the file; one installed anew has neither
the file nor anything to lose. When the two disagree the service does not
start: which of them is wrong is not something it can tell, and it removes
nothing on a guess. nova-compute keeps a compute_id file for the same
reason.
"""

import os

from oslo_log import log as logging
from oslo_utils import uuidutils

from zun.common import exception
import zun.conf
from zun import objects

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)


def _kept(path):
    """The uuid in the file, or None when there is no file."""
    try:
        with open(path) as f:
            kept = f.read().strip()
    except FileNotFoundError:
        return None
    if not uuidutils.is_uuid_like(kept):
        raise exception.HostIdentityMismatch(
            host=CONF.host, path=path, kept='(unreadable)',
            recorded='(not compared)')
    return kept


def _keep(path, uuid):
    tmp = '%s.%d.tmp' % (path, os.getpid())
    with open(tmp, 'w') as f:
        f.write(uuid + '\n')
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    LOG.info('This machine is compute node %(uuid)s; kept in %(path)s',
             {'uuid': uuid, 'path': path})


def _recorded(context, host):
    try:
        return objects.ComputeNode.get_by_name(context, host).uuid
    except exception.ComputeNodeNotFound:
        return None


def check(context, host):
    """Raise unless the records of this host name are about this machine.

    With no file yet there is nothing to disagree with: the record's uuid
    is written down if there is a record, and :func:`remember` does it
    once the first one is made.

    False when there is neither file nor record, which is what a new
    machine looks like -- and a machine under a new name, or one shown
    another cloud's database, that never had a file. The caller tells
    them apart by what the runtime holds. True otherwise.
    """
    path = CONF.compute.identity_file
    if not path:
        return True
    kept = _kept(path)
    recorded = _recorded(context, host)
    if kept is None:
        if recorded:
            _keep(path, recorded)
        return bool(recorded)
    if kept != recorded:
        raise exception.HostIdentityMismatch(
            host=host, path=path, kept=kept,
            recorded=recorded or '(no record under this name)')
    return True


def remember(context, host):
    """Write the file if it is not there and a record now is.

    True once there is a file, so that the caller can stop asking.
    """
    path = CONF.compute.identity_file
    if not path or os.path.exists(path):
        return True
    recorded = _recorded(context, host)
    if not recorded:
        return False
    _keep(path, recorded)
    return True
