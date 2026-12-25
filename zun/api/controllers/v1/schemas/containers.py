# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

import copy

from zun.api.controllers.v1.schemas import parameter_types

_legacy_container_properties = {
    'name': parameter_types.container_name,
    'image': parameter_types.image_name,
    'command': parameter_types.command,
    'cpu': parameter_types.cpu,
    'cpu_policy': parameter_types.cpu_policy,
    'memory': parameter_types.memory,
    'workdir': parameter_types.workdir,
    'auto_remove': parameter_types.auto_remove,
    'image_pull_policy': parameter_types.image_pull_policy,
    'labels': parameter_types.labels,
    'environment': parameter_types.environment,
    'restart_policy': parameter_types.restart_policy,
    'interactive': parameter_types.boolean,
    'tty': parameter_types.boolean,
    'image_driver': parameter_types.image_driver,
    'security_groups': parameter_types.security_groups,
    'hints': parameter_types.hints,
    'mounts': parameter_types.mounts,
    'nets': parameter_types.nets,
    'runtime': parameter_types.runtime,
    'hostname': parameter_types.hostname,
    'dns': parameter_types.dns,
    'dns_search': parameter_types.dns_search,
    'disk': parameter_types.disk,
    'pids_limit': parameter_types.pids_limit,
    'swap': parameter_types.swap,
    'blkio_weight': parameter_types.blkio_weight,
    'device_read_bps': parameter_types.device_bps,
    'device_write_bps': parameter_types.device_bps,
    'device_read_iops': parameter_types.device_iops,
    'device_write_iops': parameter_types.device_iops,
    'availability_zone': parameter_types.availability_zone,
    'auto_heal': parameter_types.boolean,
    'privileged': parameter_types.boolean,
    'healthcheck': parameter_types.healthcheck,
    'user': parameter_types.user,
    'exposed_ports': parameter_types.exposed_ports,
    'registry': parameter_types.container_registry,
    # 1.53
    'extra_hosts': parameter_types.extra_hosts,
    'dns_options': parameter_types.dns_options,
    'ulimits': parameter_types.ulimits,
    'shm_size': parameter_types.shm_size,
    'read_only': parameter_types.boolean,
    'init': parameter_types.boolean,
    'group_add': parameter_types.group_add,
    'oom_score_adj': parameter_types.oom_score_adj,
    'tmpfs': parameter_types.tmpfs,
}

legacy_container_create = {
    'type': 'object',
    'properties': _legacy_container_properties,
    'required': ['image'],
    'additionalProperties': False
}

_container_properties = copy.deepcopy(_legacy_container_properties)
_container_properties['command'] = parameter_types.command_list

# security_groups and exposed_ports used to be mutually exclusive, because
# exposed_ports made a security group of its own that would have fought the
# explicit ones. It is a declaration now, and the two say different things.
container_create = {
    'type': 'object',
    'properties': _container_properties,
    'required': ['image'],
    'additionalProperties': False
}

# Add host in container
container_create_v139 = copy.deepcopy(container_create)
container_create_v139['properties']['host'] = parameter_types.hostname

# Add entrypoint in container
container_create_v140 = copy.deepcopy(container_create_v139)
container_create_v140['properties']['entrypoint'] = parameter_types.entrypoint

query_param_rename = {
    'type': 'object',
    'properties': {
        'name': parameter_types.container_name
    },
    'additionalProperties': False
}

query_param_create = {
    'type': 'object',
    'properties': {
        'run': parameter_types.boolean_extended
    },
    'additionalProperties': False
}

_container_update_properties = {
    'cpu': parameter_types.cpu,
    'memory': parameter_types.memory,
    'swap': parameter_types.swap,
    'name': parameter_types.container_name,
    'auto_heal': parameter_types.boolean,
    'labels': parameter_types.labels_update,
    # 1.69: `docker update --restart`.
    'restart_policy': parameter_types.restart_policy
}

container_update = {
    'type': 'object',
    'properties': _container_update_properties,
    'additionalProperties': False
}

query_param_delete = {
    'type': 'object',
    'properties': {
        'force': parameter_types.boolean_extended,
        'all_projects': parameter_types.boolean_extended,
        'stop': parameter_types.boolean_extended
    },
    'additionalProperties': False
}

query_param_reboot = {
    'type': 'object',
    'properties': {
        'timeout': parameter_types.non_negative_integer
    },
    'additionalProperties': False
}

query_param_logs = {
    'type': 'object',
    'properties': {
        'stdout': parameter_types.boolean_extended,
        'stderr': parameter_types.boolean_extended,
        'timestamps': parameter_types.boolean_extended,
        'tail': parameter_types.str_and_int,
        'since': parameter_types.logs_since,
        'follow': parameter_types.boolean_extended,
        # 1.78: each piece with the stream it was written to.
        'apart': parameter_types.boolean_extended
    },
    'additionalProperties': False
}

query_param_top = {
    'type': 'object',
    'properties': {
        'ps_args': parameter_types.string_ps_args
    },
    'additionalProperties': False
}
query_param_stop = copy.deepcopy(query_param_reboot)
# 1.54: the signal a stop sends first, docker's `stop --signal`.
query_param_stop['properties']['signal'] = parameter_types.signal

query_param_resize = {
    'type': 'object',
    'properties': {
        'h': parameter_types.positive_integer,
        'w': parameter_types.positive_integer
    },
    'additionalProperties': False
}

query_param_execute_resize = {
    'type': 'object',
    'properties': {
        'exec_id': parameter_types.exec_id,
        'h': parameter_types.positive_integer,
        'w': parameter_types.positive_integer
    },
    'additionalProperties': False
}

query_param_signal = {
    'type': 'object',
    'properties': {
        'signal': parameter_types.signal
    },
    'additionalProperties': False
}

query_param_execute_command = {
    'type': 'object',
    'properties': {
        'run': parameter_types.boolean,
        'interactive': parameter_types.boolean,
        'command': parameter_types.exec_command,
        # 1.54: start it and do not wait, docker's `exec -d`.
        'detach': parameter_types.boolean,
        # 1.57: how long to wait for it, in seconds.
        'timeout': parameter_types.positive_integer,
        # 1.59: answer a proxy url at once and stream it there.
        'stream': parameter_types.boolean,
        'stdin': parameter_types.boolean,
        # 1.68: a streamed command on a terminal, as a user, in a
        # directory. Its environment is in the body, not in the address.
        'tty': parameter_types.boolean,
        'user': parameter_types.exec_user,
        'workdir': parameter_types.exec_workdir,
    },
    'additionalProperties': False
}

query_param_stats = {
    'type': 'object',
    'properties': {
        'raw': parameter_types.boolean_extended,
        # 1.55: read twice, this many seconds apart.
        'interval': {
            'type': ['integer', 'string'],
            'pattern': '^[0-5]$',
            'minimum': 0,
            'maximum': 5,
        },
    },
    'additionalProperties': False,
}

query_param_commit = {
    'type': 'object',
    'properties': {
        'repository': parameter_types.string_ps_args,
        'tag': parameter_types.string_ps_args,
        # 1.54
        'message': parameter_types.commit_text,
        'author': parameter_types.commit_text,
        'changes': parameter_types.commit_changes,
        'pause': parameter_types.boolean_extended,
    },
    'required': ['repository'],
    'additionalProperties': False
}
add_security_group = {
    'type': 'object',
    'properties': {
        'name': {
            'type': 'string',
            'minLength': 1,
            'maxLength': 255
        }
    },
    'additionalProperties': False
}

remove_security_group = copy.deepcopy(add_security_group)

network_detach = {
    'type': 'object',
    'properties': {
        'network': {
            'type': 'string',
            'minLength': 1,
            'maxLength': 255,
        },
        'port': {
            'type': 'string',
            'minLength': 1,
            'maxLength': 255,
        }
    },
    'oneOf': [
        {
            'required': ['network']
        },
        {
            'required': ['port']
        }
    ],
    'additionalProperties': False
}

network_attach = {
    'type': 'object',
    'properties': {
        'network': {
            'type': ['string'],
            'minLength': 1,
            'maxLength': 255,
        },
        'fixed_ip': {
            'type': ['string'],
            'oneOf': [
                {'format': 'ipv4'},
                {'format': 'ipv6'}
            ]
        },
        'port': {
            'type': ['string'],
            'maxLength': 255,
            'minLength': 1,
        }
    },
    'additionalProperties': False,
    'not': {'required': ['port', 'network']}
}
