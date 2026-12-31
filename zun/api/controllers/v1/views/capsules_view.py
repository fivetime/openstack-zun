#    Copyright 2017 ARM Holdings.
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
from zun.api.controllers.v1.views import containers_view
from zun.api import servicegroup
from zun.common import consts
from zun.common.policies import capsule as policies
from zun.compute import move
import zun.conf
from zun.db import api as dbapi


CONF = zun.conf.CONF

_basic_keys = (
    'uuid',
    'user_id',
    'project_id',
    'created_at',
    'updated_at',
    'addresses',
    'status',
    'status_reason',
    # 'released' once a capsule that will not run again has given back its
    # VM, volumes, addresses and quota: what tells a caller the record is
    # kept to be read and costs nothing (consts.CAPSULE_RELEASED).
    'status_detail',
    'restart_policy',
    'name',
    'labels',
    'annotations',
    'memory',
    'cpu',
    'init_containers',
    'containers',
    'host',
    'host_status',
    'move_status',
    'client_token',
    'failed_container',
    'grace_period',
    # The tier this capsule actually runs under. Serialized so a caller can
    # verify the runtime it asked for is the one it got -- an asked-for tier
    # that silently fell back to the default is exactly the failure mode the
    # template field was added to close.
    'runtime',
)


def host_statuses(context, capsules):
    return containers_view.host_statuses(
        context, capsules, policies.CAPSULE % 'get:host_status')


def hosts_and_their_heartbeat(context, capsules):
    return containers_view.hosts_and_their_heartbeat(
        context, capsules, policies.CAPSULE % 'get:host_status')


#: The states a capsule is in while it is being moved, or after a move of
#: it failed. Any other has no move worth asking the records about, which
#: is nearly every capsule of nearly every listing.
_MAY_BE_IN_A_MOVE = (consts.REBUILDING, consts.CREATING, consts.ERROR)


def move_statuses(context, capsules):
    """{uuid: moving, waiting or failed} of those a move says so of."""
    asked = [c.uuid for c in capsules if c.status in _MAY_BE_IN_A_MOVE]
    if not asked:
        return {}
    by_uuid = {c.uuid: c for c in capsules}
    said = {}
    for uuid, last in dbapi.last_moves(context, asked).items():
        status = move.status_for_owner(last, by_uuid[uuid].status)
        if status:
            said[uuid] = status
    return said


def format_capsule(url, capsule, context, legacy_api_version=False,
                   hosts=None, moves=None):
    def transform(key, value):
        if key not in _basic_keys:
            return
        # strip the key if it is not allowed by policy
        policy_action = policies.CAPSULE % ('get:%s' % key)
        if not context.can(policy_action, fatal=False, might_not_exist=True):
            return
        if key == 'uuid':
            yield ('uuid', value)
            yield ('links', [link.make_link(
                'self', url, 'capsules', value),
                link.make_link(
                    'bookmark', url,
                    'capsules', value,
                    bookmark=True)])
            if legacy_api_version:
                yield ('volumes_info', {})
                yield ('containers_uuids', [])
                yield ('init_containers_uuids', [])
                yield ('capsule_version', '')
        elif key == 'init_containers':
            containers = []
            for c in capsule.init_containers:
                container = containers_view.format_container(
                    context, None, c)
                containers.append(container)
            yield ('init_containers', containers)
        elif key == 'containers':
            containers = []
            for c in capsule.containers:
                container = containers_view.format_container(
                    context, None, c)
                containers.append(container)
            yield ('containers', containers)
        elif key == 'name':
            if legacy_api_version:
                yield ('meta_name', value)
            else:
                yield (key, value)
        elif key == 'labels':
            if legacy_api_version:
                yield ('meta_labels', value)
            else:
                yield (key, value)
        elif key == 'grace_period':
            # What it will be given: what it asked for, or the most that
            # is allowed (capsule_grace_period_max, as this service has
            # it). Who asked for more is to be told.
            if value is not None:
                value = min(value, CONF.compute.capsule_grace_period_max)
            yield (key, value)
        elif key == 'restart_policy':
            if legacy_api_version:
                if 'Name' in value:
                    yield (key, value['Name'])
            else:
                yield (key, value)
        else:
            yield (key, value)

    fields = capsule.as_dict()
    if hosts is None:
        hosts = host_statuses(context, [capsule])
    if hosts is not None:
        fields['host_status'] = hosts.get(capsule.host,
                                          servicegroup.HOST_NONE)
    if moves is None:
        moves = move_statuses(context, [capsule])
    fields['move_status'] = moves.get(capsule.uuid)
    return dict(itertools.chain.from_iterable(
        transform(k, v) for k, v in fields.items()))
