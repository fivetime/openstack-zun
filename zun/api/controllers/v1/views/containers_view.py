#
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

import itertools

from zun.api.controllers import link
from zun.api import servicegroup
from zun.common.policies import container as policies
from zun.db import api as dbapi

_basic_keys = (
    'uuid',
    'user_id',
    'project_id',
    'name',
    'image',
    'links',
    'command',
    'status',
    'status_reason',
    'task_state',
    'cpu',
    'memory',
    'environment',
    'workdir',
    'ports',
    'hostname',
    'labels',
    'addresses',
    'image_pull_policy',
    'host',
    'host_status',
    'restart_policy',
    'status_detail',
    'exit_code',
    'restart_count',
    'oom_killed',
    'finished_at',
    'health',
    'health_log',
    'failing_streak',
    'user',
    'dns_options',
    'extra_hosts',
    'ulimits',
    'shm_size',
    'read_only',
    'init',
    'group_add',
    'oom_score_adj',
    'tmpfs',
    'dns',
    'dns_search',
    'interactive',
    'tty',
    'image_driver',
    'security_groups',
    'exposed_ports',
    'auto_remove',
    'runtime',
    'disk',
    'pids_limit',
    'swap',
    'blkio_weight',
    'device_read_bps',
    'device_write_bps',
    'device_read_iops',
    'device_write_iops',
    'auto_heal',
    'privileged',
    'healthcheck',
    'cpu_policy',
    'registry_id',
    'entrypoint',
    'created_at',
    'updated_at',
    'started_at',
    'size_rw',
    'size_measured_at',
    'mounts',
)


def host_statuses(context, records,
                  action=policies.CONTAINER % 'get_one:host_status'):
    """What the hosts of these containers are, for who may see it.

    None for who may not: nothing is looked up then.
    """
    return hosts_and_their_heartbeat(context, records, action)[0]


def hosts_and_their_heartbeat(
        context, records, action=policies.CONTAINER % 'get_one:host_status'):
    """host_statuses(), and how often those hosts say they are up.

    Both None for who may not see what a host is.
    """
    if not context.can(action, fatal=False):
        return None, None
    return servicegroup.hosts_and_their_heartbeat(
        context, [record.host for record in records])


def mounts_of(context, container):
    """Which volume this container has at which path (1.91).

    A volume made for the container -- asked for by size alone -- is in
    the project's volumes under an id nothing else connects to the
    container: this is what does. Files written into a container are
    kept as mappings too and are no volumes; they are left out.
    """
    return mounts_of_each(context, [container])[container.uuid]


def mounts_of_each(context, containers):
    """mounts_of() every container of a listing, by uuid (1.92).

    One question for all of them.
    """
    found = {container.uuid: [] for container in containers}
    # Rows, not objects: an object reads its volume by itself when it is
    # asked about it, one query each, and one deleted meanwhile failed
    # the whole listing.
    for row in dbapi.list_volume_mappings_of(context, list(found)):
        if row['cinder_volume_id'] and row['container_uuid'] in found:
            found[row['container_uuid']].append(
                {'type': row['volume_provider'],
                 'source': row['cinder_volume_id'],
                 'destination': row['container_path'],
                 'read_only': bool(row['read_only']),
                 'auto_remove': bool(row['auto_remove'])})
    return found


def format_container(context, url, container, usage=None, hosts=None,
                     mounts=None):
    """One container as the API shows it.

    `usage` is the writable-layer size the node running it measured for
    this request, when the caller asked for it (``size=true``, 1.55) --
    a measurement, never stored. Absent, the size fields read as null:
    unknown, which is distinct from zero and is the honest answer when
    nobody asked or the node could not be reached.

    `hosts` is what host_statuses() said of a list this container is in.
    A member of a capsule has none: the capsule has it.

    `mounts` is what mounts_of() said of this container (1.91), or
    mounts_of_each() of a listing it is in (1.92); left out elsewhere.
    """
    def transform(key, value):
        if key not in _basic_keys:
            return
        # strip the key if it is not allowed by policy
        policy_action = policies.CONTAINER % ('get_one:%s' % key)
        if not context.can(policy_action, fatal=False, might_not_exist=True):
            return
        if key == 'uuid':
            yield ('uuid', value)
            if url:
                yield ('links', [link.make_link(
                    'self', url, 'containers', value),
                    link.make_link(
                        'bookmark', url,
                        'containers', value,
                        bookmark=True)])
        elif key == 'registry_id':
            if value:
                # the value is an internal id so replace it with the
                # user-facing uuid
                value = container.registry.uuid
            yield ('registry_id', value)
        else:
            yield (key, value)

    fields = container.as_dict()
    usage = usage or {}
    fields['size_rw'] = usage.get('size_rw')
    fields['size_measured_at'] = usage.get('measured_at')
    if mounts is not None:
        fields['mounts'] = mounts
    if hosts is None and url is not None:
        hosts = host_statuses(context, [container])
    if hosts is not None:
        fields['host_status'] = hosts.get(container.host,
                                          servicegroup.HOST_NONE)
    return dict(itertools.chain.from_iterable(
        transform(k, v) for k, v in fields.items()))
