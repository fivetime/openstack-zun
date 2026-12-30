# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

from oslo_policy import policy

from zun.common.policies import base

CAPSULE = 'capsule:%s'

rules = [
    # FIXME(lbragstad): This API call isn't actually listed in zun's API
    # reference:
    # https://docs.openstack.org/api-ref/application-container/
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'create',
        check_str=base.RULE_ADMIN_OR_OWNER,
        description='Create a capsule',
        operations=[
            {
                'path': '/v1/capsules/',
                'method': 'POST'
            }
        ]
    ),
    # FIXME(lbragstad): This API call isn't actually listed in zun's API
    # reference:
    # https://docs.openstack.org/api-ref/application-container/
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'create:privileged',
        check_str=base.RULE_ADMIN_API,
        description=('Create a capsule with a container whose '
                     'securityContext.privileged is true. On a runtime that '
                     'shares the host kernel, such a container has the host.'),
        operations=[
            {
                'path': '/v1/capsules/',
                'method': 'POST'
            }
        ]
    ),
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'create:runtime',
        check_str=base.RULE_ADMIN_API,
        description=('Create a capsule under the runtime the template names. '
                     'For anyone else the name is ignored and the capsule '
                     'runs under the runtime of the node that takes it.'),
        operations=[
            {
                'path': '/v1/capsules/',
                'method': 'POST'
            }
        ]
    ),
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'evacuate',
        check_str=base.RULE_ADMIN_API,
        description=('Move a capsule off a host that lost power, or give '
                     'such a move up. For whoever watches the hosts, not for '
                     'the owner of the capsule.'),
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}/evacuate',
                'method': 'POST'
            },
            {
                'path': '/v1/capsules/{capsule_ident}/evacuate',
                'method': 'DELETE'
            }
        ]
    ),
    policy.DocumentedRuleDefault(
        name='move:get_all',
        check_str=base.RULE_ADMIN_API,
        description=('List the moves of containers and capsules off hosts '
                     'that lost power.'),
        operations=[
            {
                'path': '/v1/moves',
                'method': 'GET'
            }
        ]
    ),
    # FIXME(lbragstad): This API call isn't actually listed in zun's API
    # reference:
    # https://docs.openstack.org/api-ref/application-container/
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'delete',
        check_str=base.RULE_ADMIN_OR_OWNER,
        description='Delete a capsule',
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}',
                'method': 'DELETE'
            }
        ]
    ),
    # FIXME(lbragstad): This API call isn't actually listed in zun's API
    # reference:
    # https://docs.openstack.org/api-ref/application-container/
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'delete_all_projects',
        check_str=base.RULE_ADMIN_API,
        description='Delete a container in any project.',
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}',
                'method': 'DELETE'
            }
        ]
    ),
    # FIXME(lbragstad): This API call isn't actually listed in zun's API
    # reference:
    # https://docs.openstack.org/api-ref/application-container/
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'get',
        check_str=base.RULE_ADMIN_OR_OWNER,
        description='Retrieve the details of a capsule.',
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}',
                'method': 'GET'
            }
        ]
    ),
    # FIXME(lbragstad): This API call isn't actually listed in zun's API
    # reference:
    # https://docs.openstack.org/api-ref/application-container/
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'logs',
        check_str=base.RULE_ADMIN_OR_OWNER,
        description='Read the logs of a container in a capsule.',
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}/logs',
                'method': 'GET'
            }
        ]
    ),
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'execute',
        check_str=base.RULE_ADMIN_OR_OWNER,
        description='Run a command in a container of a capsule.',
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}/execute',
                'method': 'POST'
            }
        ]
    ),
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'extend_volume',
        check_str=base.RULE_ADMIN_OR_OWNER,
        description='Make a capsule see a volume that has been grown.',
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}/extend_volume',
                'method': 'POST'
            }
        ]
    ),
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'update_file',
        check_str=base.RULE_ADMIN_OR_OWNER,
        description='Replace the contents of a capsule file volume.',
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}/update_file',
                'method': 'POST'
            }
        ]
    ),
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'stats',
        check_str=base.RULE_ADMIN_OR_OWNER,
        description='Read the resource usage of a capsule\'s containers.',
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}/stats',
                'method': 'GET'
            }
        ]
    ),
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'get:host',
        check_str=base.RULE_ADMIN_API,
        description='Retrieve the host field of a capsule.',
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}',
                'method': 'GET'
            },
            {
                'path': '/v1/capsules',
                'method': 'GET'
            },
            {
                'path': '/v1/capsules',
                'method': 'POST'
            },
        ]
    ),
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'get:host_status',
        check_str=base.RULE_ADMIN_OR_OWNER,
        description=(
            'Retrieve the host_status field of capsules: whether the node '
            'it is on is up. It does not name the node, and tenants act on '
            'it; restrict it to keep the state of the nodes from them.'),
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}',
                'method': 'GET'
            },
            {
                'path': '/v1/capsules',
                'method': 'GET'
            },
            {
                'path': '/v1/capsules',
                'method': 'POST'
            },
        ]
    ),
    # FIXME(lbragstad): This API call isn't actually listed in zun's API
    # reference:
    # https://docs.openstack.org/api-ref/application-container/
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'get_one_all_projects',
        check_str=base.RULE_ADMIN_API,
        description='Retrieve the details of a capsule in any project.',
        operations=[
            {
                'path': '/v1/capsules/{capsule_ident}',
                'method': 'GET'
            }
        ]
    ),
    # FIXME(lbragstad): This API call isn't actually listed in zun's API
    # reference:
    # https://docs.openstack.org/api-ref/application-container/
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'get_all',
        check_str=base.RULE_ADMIN_OR_OWNER,
        description='List all capsules.',
        operations=[
            {
                'path': '/v1/capsules/',
                'method': 'GET'
            }
        ]
    ),
    # FIXME(lbragstad): This API call isn't actually listed in zun's API
    # reference:
    # https://docs.openstack.org/api-ref/application-container/
    policy.DocumentedRuleDefault(
        name=CAPSULE % 'get_all_all_projects',
        check_str=base.RULE_ADMIN_API,
        description='List all capsules across projects.',
        operations=[
            {
                'path': '/v1/capsules/',
                'method': 'GET'
            }
        ]
    ),
]


def list_rules():
    return rules
