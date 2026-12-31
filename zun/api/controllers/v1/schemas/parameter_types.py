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
import signal
import zun.conf

CONF = zun.conf.CONF

image_driver_list = [driver for driver in CONF.image_driver_list]

image_driver_list_with_none = image_driver_list + [None, 'None']

non_negative_integer = {
    'type': ['integer', 'string'],
    'pattern': '^[0-9]*$', 'minimum': 0
}

positive_integer = {
    'type': ['integer', 'string'],
    'pattern': '^[0-9]*$', 'minimum': 1
}

boolean_extended = {
    'type': ['boolean', 'string'],
    'enum': [True, 'True', 'TRUE', 'true', '1', 'ON', 'On', 'on',
             'YES', 'Yes', 'yes',
             False, 'False', 'FALSE', 'false', '0', 'OFF', 'Off', 'off',
             'NO', 'No', 'no'],
}

boolean = {
    'type': ['boolean', 'string'],
    'enum': [True, 'True', 'true', False, 'False', 'false'],
}

image_driver = {
    'type': ['string', 'null'],
    'enum': image_driver_list_with_none
}

container_name = {
    'type': ['string', 'null'],
    # A single character is a name: kubernetes accepts container names of one
    # character, and a capsule built from such a pod was rejected outright.
    # Both the length and the pattern had to change -- the old pattern
    # required a second character of its own accord.
    'minLength': 1,
    'maxLength': 255,
    'pattern': '^[a-zA-Z0-9][a-zA-Z0-9_.-]*$'
}

hex_uuid = {
    'type': 'string',
    'maxLength': 32,
    'minLength': 32,
    'pattern': '^[a-fA-F0-9]*$'
}

image_name = {
    'type': 'string',
    'minLength': 2,
    'maxLength': 255,
    'pattern': '[a-zA-Z0-9][a-zA-Z0-9_.-]'
}

image_host = {
    'type': 'string',
    'minLength': 2,
    'maxLength': 255,
    'pattern': '[a-zA-Z0-9][a-zA-Z0-9_.-]'
}

command = {
    'type': ['string', 'null']
}

command_list = {
    'type': ['array', 'null']
}

entrypoint = {
    'type': ['array', 'null']
}

auto_remove = {
    'type': ['boolean', 'null']
}

cpu = {
    'type': ['number', 'string', 'null'],
    'pattern': r'^[0-9]*(\.([0-9]+))?$',
    'minLength': 1,
    'minimum': CONF.minimum_cpus,
    'maximum': CONF.maximum_cpus,
}

cpu_policy = {
    'type': 'string',
    'enum': ['dedicated', 'shared']
}

# TODO(pksingh) Memory provided must be in MBs
# Will find another way if people dont find it useful.
memory = {
    'type': ['string', 'integer', 'null'],
    'minimum': CONF.minimum_memory,
    'maximum': CONF.maximum_memory,
    'pattern': '^[0-9]+$'
}

# Flavor-driven per-container limits. Ranges are hard schema guards so a
# tenant cannot talk itself into a wider allowance than any flavor grants;
# absent (null) means "operator default / runtime default".
pids_limit = {
    'type': ['integer', 'null'],
    'minimum': 8,
    'maximum': 32768,
}

swap = {
    # MB of swap on top of the memory limit. 0 forbids swap, -1 allows it
    # without limit. The runtime is told memory plus swap as one total; that
    # arithmetic belongs to the driver, not to whoever fills this in.
    'type': ['integer', 'null'],
    'minimum': -1,
}

blkio_weight = {
    'type': ['integer', 'null'],
    'minimum': 10,
    'maximum': 1000,
}

device_bps = {
    # bytes/second on the device backing the docker data root
    'type': ['integer', 'null'],
    'minimum': 1,
}

device_iops = {
    'type': ['integer', 'null'],
    'minimum': 1,
}

disk = {
    'type': ['string', 'integer', 'null'],
    'minimum': CONF.minimum_disk,
    'maximum': CONF.maximum_disk,
    'pattern': '^[0-9]+$'
}

workdir = {
    'type': ['string', 'null']
}

image_pull_policy = {
    'type': ['string', 'null'],
    'enum': ['never', 'always', 'ifnotpresent',
             'Never', 'Always', 'IfNotPresent', None]
}

labels = {
    'type': ['object', 'null']
}

# The labels an update replaces those of a container with. Strings only:
# what the record keeps them as.
labels_update = {
    'type': 'object',
    'additionalProperties': {'type': 'string'}
}

annotations = {
    'type': ['object', 'null']
}

hints = {
    'type': ['object', 'null']
}

nets = {
    'type': ['array', 'null'],
    'items': {
        'type': 'object',
        'properties': {
            'network': {
                'type': ['string'],
                'minLength': 1,
                'maxLength': 255,
            },
            'v4-fixed-ip': {
                'type': ['string'],
                'format': 'ipv4'
            },
            'v6-fixed-ip': {
                'type': ['string'],
                'format': 'ipv6'
            },
            'port': {
                'type': ['string'],
                'maxLength': 255,
                'minLength': 1,
            }
        },
        'additionalProperties': False,
        'oneOf': [
            {
                'required': ['network']
            },
            {
                'required': ['port']
            }
        ]
    }
}

availability_zone = {
    'type': ['string', 'null'],
    'minLength': 1,
    'maxLength': 255,
}

# ⚠️ This used to describe its members under `items`, which JSON Schema
# applies to arrays only: for an object nothing was checked at all. The
# members are now under `properties`. Other keys are still let through --
# the capsule path keeps its probes and security context in the same
# column (k8s_probes, k8s_security_context), and a stored spec with them
# must still be accepted when it comes back through here.
healthcheck = {
    'type': ['object', 'null'],
    'properties': {
        'cmd': {
            'type': ['string'],
            'minLength': 1,
            'maxLength': 255
        },
        # Seconds, like interval and timeout.
        'interval': {
            'type': ['integer', 'null'],
            'minimum': 0,
        },
        'retries': {
            'type': ['integer', 'null'],
            'minimum': 0,
        },
        'timeout': {
            'type': ['integer', 'null'],
            'minimum': 0,
        },
        # 1.53: seconds during which a failing check is not counted,
        # docker's --health-start-period.
        'start_period': {
            'type': ['integer', 'null'],
            'minimum': 0,
        },
        # 1.53: switch off the image's own HEALTHCHECK, docker's
        # --no-healthcheck (Test ["NONE"]). Not together with cmd.
        'disable': {
            'type': ['boolean', 'null'],
        },
    },
}

# 1.53 -- create-time options docker has and this API had no field for.
# Each was refused by name at the gateway in front of this service.

# docker's --add-host, as it writes it: "name:address". The address may be
# IPv6, which has colons of its own, so only the first colon separates.
extra_hosts = {
    'type': ['array', 'null'],
    'items': {
        'type': 'string',
        'minLength': 3,
        'maxLength': 300,
        'pattern': '^[^\\s:]+:[^\\s]+$',
    },
    'maxItems': 64,
}

# docker's --dns-option: resolver options such as "ndots:2", "timeout:1",
# "edns0", one per item.
dns_options = {
    'type': ['array', 'null'],
    'items': {
        'type': 'string',
        'minLength': 1,
        'maxLength': 64,
        'pattern': '^[A-Za-z0-9_-]+(:[0-9]+)?$',
    },
    'maxItems': 16,
}

# docker's --ulimit: one entry per resource, both bounds required, -1 for
# unlimited as docker takes it.
ulimits = {
    'type': ['array', 'null'],
    'items': {
        'type': 'object',
        'properties': {
            'name': {
                'type': 'string',
                'enum': ['core', 'cpu', 'data', 'fsize', 'locks', 'memlock',
                         'msgqueue', 'nice', 'nofile', 'nproc', 'rss',
                         'rtprio', 'rttime', 'sigpending', 'stack'],
            },
            'soft': {'type': 'integer', 'minimum': -1},
            'hard': {'type': 'integer', 'minimum': -1},
        },
        'required': ['name', 'soft', 'hard'],
        'additionalProperties': False,
    },
    'maxItems': 16,
}

# The size of the container's /dev/shm in MiB, the unit `memory` is in.
shm_size = {
    'type': ['integer', 'null'],
    'minimum': 1,
    'maximum': 65536,
}

# docker's --group-add: supplementary groups, by name or number.
group_add = {
    'type': ['array', 'null'],
    'items': {
        'type': 'string',
        'minLength': 1,
        'maxLength': 64,
        'pattern': '^[^\\s:]+$',
    },
    'maxItems': 32,
}

oom_score_adj = {
    'type': ['integer', 'null'],
    'minimum': -1000,
    'maximum': 1000,
}

# docker's --tmpfs: an in-memory mount per path, with its mount options
# ("rw,size=64m,mode=1777"), which may be empty.
tmpfs = {
    'type': ['object', 'null'],
    'patternProperties': {
        '^/[^\\s,]*$': {
            'type': 'string',
            'maxLength': 255,
            'pattern': '^[A-Za-z0-9=,._-]*$',
        },
    },
    'additionalProperties': False,
    'maxProperties': 16,
}

exposed_ports = {
    'type': ['object', 'null']
}

mounts = {
    'type': ['array', 'null'],
    'items': {
        'type': 'object',
        'properties': {
            'type': {
                'type': ['string'],
            },
            'source': {
                'type': ['string'],
            },
            'destination': {
                'type': ['string'],
            },
            'size': {
                'type': ['string', 'integer'],
            },
            # 1.64, a volume made from a size only: the Cinder volume type
            # it is made with, by name or ID. Absent is Cinder's default.
            'volume_type': {
                'type': ['string', 'null'],
                'minLength': 1,
                'maxLength': 255,
            },
            # 1.72, a volume given as source only: attached when the
            # container starts, not when it is created, so that it may
            # still be another container's until then.
            'attach_at_start': {
                'type': ['boolean', 'null'],
            },
            # Per-volume io ceilings, applied to the block device this mount
            # resolves to on the node. Absent means unlimited.
            'read_bps': {
                'type': ['integer', 'null'],
                'minimum': 1,
            },
            'write_bps': {
                'type': ['integer', 'null'],
                'minimum': 1,
            },
            'read_iops': {
                'type': ['integer', 'null'],
                'minimum': 1,
            },
            'write_iops': {
                'type': ['integer', 'null'],
                'minimum': 1,
            },
            # Mounted read-only: the container can read it and cannot
            # write it. For a contents (bind) volume that is also what
            # keeps the file from growing on the node's disk.
            'read_only': {
                'type': ['boolean', 'null'],
            },
            # 1.54, contents (bind) volumes only: the file's mode and
            # owner as the container sees them.
            'mode': {
                'type': ['integer', 'null'],
                'minimum': 0,
                'maximum': 0o7777,
            },
            'uid': {
                'type': ['integer', 'null'],
                'minimum': 0,
                'maximum': 4294967294,
            },
            'gid': {
                'type': ['integer', 'null'],
                'minimum': 0,
                'maximum': 4294967294,
            },
        },
        'additionalProperties': False,
        'anyOf': [
            {
                'required': ['source', 'destination']
            },
            {
                'required': ['size', 'destination']
            }
        ]
    }
}

environment = {
    'type': ['object', 'null'],
    'patternProperties': {
        '.+': {
            # null (1.54): the variable is removed from what the image
            # sets, docker's `-e NAME` with no value.
            'type': ['string', 'null']
        },
    },
}

hostname = {
    'type': ['string', 'null'],
    'minLength': 2,
    'maxLength': 63
}

runtime = {
    'type': ['string', 'null'],
}

# Which user a container's process runs as, in the four shapes docker
# accepts: `uid`, `uid:gid`, `name` and `name:group`. Held as written --
# a name is resolved by the image, which is the only thing that can, so
# splitting it here would mean deciding what cannot be decided here.
user = {
    'type': ['string', 'null'],
    'minLength': 1,
    'maxLength': 255,
    'pattern': '^[^\\s:][^\\s:]*(:[^\\s:]+)?$',
}

image_id = {
    'type': ['string', 'null'],
    'minLength': 2,
    'maxLength': 255,
    'pattern': '[a-zA-Z0-9][a-zA-Z0-9_.-]'
}

repo = {
    'type': 'string',
    'minLength': 2,
    'maxLength': 255,
    'pattern': '[a-zA-Z0-9][a-zA-Z0-9_.-]'
}


tag = copy.deepcopy(image_id)

size = {
    'type': ['string', 'integer', 'null'],
    'pattern': '^[0-9]+[b|B|k|K|m|M|g|G]?$',
}

restart_policy = {
    'type': ['object', 'null'],
    "properties": {
        "Name": {"type": ["string"],
                 "enum": ['no', 'always', 'on-failure', 'unless-stopped']},
        "MaximumRetryCount": {"type": ['integer', 'string', 'null'],
                              "minimum": 0, 'pattern': '^[0-9]+$'},
    },
    "additionalProperties": False,
    "required": ['Name']
}

string_ps_args = {
    'type': ['string'],
    'pattern': '[a-zA-Z- ,+]*'
}

str_and_int = {
    'type': ['string', 'integer', 'null'],
}

logs_since = {
    'type': ['string', 'integer', 'null'],
    'pattern': '(^[0-9]*$)|\
([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2},[0-9]{1,3})'
}

exec_id = {
    'type': 'string',
    'maxLength': 64,
    'minLength': 64,
    'pattern': '^[a-f0-9]*$'
}

hostname = {
    'type': 'string', 'minLength': 1, 'maxLength': 255,
    # NOTE: 'host' is defined in "services" table, and that
    # means a hostname. The hostname grammar in RFC952 does
    # not allow for underscores in hostnames. However, this
    # schema allows them, because it sometimes occurs in
    # real systems.
    'pattern': '^[a-zA-Z0-9-._]*$',
}

SIGNALS = ['None']
signals = [n.name for n in signal.Signals]
for s in signals:
    SIGNALS.append(s)
    SIGNALS.append(s.replace('SIG', ''))
    SIGNALS.append(s.lower())
    SIGNALS.append(s.lower().replace('sig', ''))
    SIGNALS.append(str(int(getattr(signal, s))))

signal = {
    'type': ['string', 'null'],
    'enum': SIGNALS
}

exec_command = {
    'type': ['string'],
    'minLength': 1,
}

# 1.68: who a streamed command runs as -- a name or a number, with a
# group after a colon, as docker's `exec -u` takes it -- and where.
exec_user = {
    'type': ['string'],
    'minLength': 1,
    'maxLength': 255,
    'pattern': '^[A-Za-z0-9_][A-Za-z0-9_.-]*(:[A-Za-z0-9_][A-Za-z0-9_.-]*)?$',
}

exec_workdir = {
    'type': ['string'],
    'minLength': 1,
    'maxLength': 4096,
    'pattern': '^/',
}

exec_environment = {
    'type': 'object',
    'maxProperties': 256,
    'patternProperties': {
        '^[^=\\x00]+$': {'type': 'string', 'maxLength': 131072},
    },
    'additionalProperties': False,
}

# 1.54: docker's commit options. `changes` is Dockerfile instructions,
# one per line, of the kinds docker's commit applies.
commit_changes = {
    'type': ['string', 'null'],
    'maxLength': 16384,
    'pattern': '^(\\s*(CMD|ENTRYPOINT|ENV|EXPOSE|LABEL|STOPSIGNAL|USER|'
               'VOLUME|WORKDIR)\\s[^\\n]*(\\n|$))*$',
}

commit_text = {
    'type': ['string', 'null'],
    'maxLength': 4096,
}

dns = {
    'type': ['array', 'null'],
    'items': {
        'type': 'string',
        'minLength': 1,
        'maxLength': 255,
    },
    'maxItems': 3,
}

dns_search = {
    'type': ['array', 'null'],
    'items': {
        'type': 'string',
        'minLength': 1,
        'maxLength': 255,
    },
    'maxItems': 6,
}


security_groups = {
    'type': ['array', 'null'],
    'items': {
        'type': 'string',
        'minLength': 1,
        'maxLength': 255
    }
}

capsule_kind = {
    "type": ["string"],
    'enum': ['capsule', 'Capsule']
}

capsule_version = {
    "type": ["string"],
    'enum': ['beta', 'Beta']
}

capsule_metadata = {
    "type": ["object"],
    "properties": {
        "labels": labels,
        "annotations": annotations,
        # use the same format as container name
        "name": container_name,
    }
}

capsule_restart_policy = {
    "type": ["string"],
    "enum": ['Always', 'OnFailure', 'Never']
}

capsule_container_command = {
    'type': ['array'],
    'items': command
}

capsule_container_args = capsule_container_command

capsule_container_resources = {
    'type': ['object'],
    'properties': {
        'requests': {
            "type": ["object"],
            'properties': {
                'cpu': cpu,
                'memory': memory,
                # 1.73: GiB, the root filesystem's writable layer.
                'disk': disk,
            },
            'additionalProperties': False,
        },
    },
    "additionalProperties": False,
}

capsule_port_protocol = {
    "type": ["string"],
    'enum': ['TCP', 'UDP']
}

capsule_container_ports = {
    'type': ['array'],
    'items': {
        'type': 'object',
        'properties': {
            'name': container_name,
            'containerPort': non_negative_integer,
            'hostPort': non_negative_integer,
            'protocol': capsule_port_protocol,
        },
        'additionalProperties': False,
        'required': ['containerPort']
    }
}

volume_name = {
    'type': ['string'],
    # One character is a name here for the same reason it is for containers:
    # kubernetes allows it, and both the length and the pattern had to move --
    # the old pattern demanded a second character by itself.
    'minLength': 1,
    'maxLength': 255,
    'pattern': '^[a-zA-Z0-9][a-zA-Z0-9_.-]*$'
}

capsule_volume_path = {
    'type': ['string']
}

# Relative, and nowhere up: it is resolved inside the VM, which refuses the
# same things, but by then the capsule is made and the refusal is a failure.
capsule_volume_sub_path = {
    'type': ['string', 'null'],
    'maxLength': 1024,
    'pattern': r'^(?!/)(?!(.*/)?\.\.(/|$))[^\x00]*$',
}

capsule_container_volume_list = {
    'type': ['array'],
    'items': {
        'type': 'object',
        'properties': {
            'name': volume_name,
            'mountPath': capsule_volume_path,
            'readOnly': boolean,
            # 1.73: what of the volume to mount, made if it is not there.
            'subPath': capsule_volume_sub_path,
        },
        'additionalProperties': False,
        'required': ['name', 'mountPath']
    }
}


# A Kubernetes probe as it arrives in a capsule template. The shape follows
# core/v1.Probe so a caller can pass the pod's probe through unchanged; what a
# capsule can actually execute is decided by the driver, not here.
capsule_probe = {
    'type': ['object', 'null'],
    'properties': {
        'exec': {
            'type': 'object',
            'properties': {
                'command': {'type': 'array', 'items': {'type': 'string'}},
            },
            'additionalProperties': False,
        },
        'httpGet': {
            'type': 'object',
            'properties': {
                'path': {'type': ['string', 'null']},
                'port': {'type': ['integer', 'string']},
                'host': {'type': ['string', 'null']},
                'scheme': {'type': ['string', 'null'],
                           'enum': ['HTTP', 'HTTPS', None]},
                'httpHeaders': {'type': ['array', 'null']},
            },
            'additionalProperties': False,
        },
        'tcpSocket': {
            'type': 'object',
            'properties': {
                'port': {'type': ['integer', 'string']},
                'host': {'type': ['string', 'null']},
            },
            'additionalProperties': False,
        },
        'grpc': {
            'type': 'object',
            'properties': {
                'port': {'type': ['integer']},
                'service': {'type': ['string', 'null']},
            },
            'additionalProperties': False,
        },
        'initialDelaySeconds': {'type': ['integer', 'null']},
        'periodSeconds': {'type': ['integer', 'null']},
        'timeoutSeconds': {'type': ['integer', 'null']},
        'successThreshold': {'type': ['integer', 'null']},
        'failureThreshold': {'type': ['integer', 'null']},
        'terminationGracePeriodSeconds': {'type': ['integer', 'null']},
    },
    'additionalProperties': False,
}

# What of a Kubernetes securityContext the CRI runtime can be told. Anything
# outside this is refused rather than dropped: the field that goes missing is
# always the one that made the container safer.
capsule_security_context = {
    'type': ['object'],
    'properties': {
        # Whether a caller may have it is the capsule:create:privileged rule.
        'privileged': {'type': ['boolean']},
        'runAsUser': non_negative_integer,
        'runAsGroup': non_negative_integer,
        # Pod-level in Kubernetes; per-container here because the runtime
        # applies groups per container. The volume-ownership half lives on the
        # cinder volume spec; this half puts the group on the process.
        'fsGroup': non_negative_integer,
        'readOnlyRootFilesystem': boolean,
        'allowPrivilegeEscalation': boolean,
        'capabilities': {
            'type': ['object'],
            'properties': {
                'add': {'type': ['array'], 'items': {'type': 'string'}},
                'drop': {'type': ['array'], 'items': {'type': 'string'}},
            },
            'additionalProperties': False,
        },
        'seccompProfile': {
            'type': ['object'],
            'properties': {
                'type': {'type': ['string'],
                         'enum': ['RuntimeDefault', 'Unconfined', 'Localhost']},
                'localhostProfile': {'type': ['string']},
            },
            'additionalProperties': False,
        },
    },
    'additionalProperties': False,
}

container_registry = {
    'type': ['string'],
    'minLength': 2,
    'maxLength': 255,
    'pattern': '^[a-zA-Z0-9][a-zA-Z0-9_.-]+$'
}

# What a container asks to be done around its life, as a pod writes it:
# one handler, a command in the container or a wait. An httpGet is not
# taken: nothing outside a capsule reaches it, and whoever makes capsules
# of pods rewrites one into a command, as it does a probe's.
capsule_lifecycle_handler = {
    'type': 'object',
    'properties': {
        'exec': {
            'type': 'object',
            'properties': {
                'command': {'type': 'array', 'minItems': 1,
                            'items': {'type': 'string'}},
            },
            'required': ['command'],
            'additionalProperties': False,
        },
        'sleep': {
            'type': 'object',
            'properties': {
                'seconds': {'type': 'integer', 'minimum': 0},
            },
            'required': ['seconds'],
            'additionalProperties': False,
        },
    },
    'additionalProperties': False,
    'minProperties': 1,
    'maxProperties': 1,
}

capsule_lifecycle = {
    'type': ['object', 'null'],
    'properties': {
        'preStop': capsule_lifecycle_handler,
        'postStart': capsule_lifecycle_handler,
    },
    'additionalProperties': False,
}

capsule_containers_list = {
    'type': ['array'],
    'items': {
        'type': 'object',
        'properties': {
            'name': container_name,
            'image': image_name,
            'command': capsule_container_command,
            'args': capsule_container_args,
            'resources': capsule_container_resources,
            'ports': capsule_container_ports,
            'volumeMounts': capsule_container_volume_list,
            'env': environment,
            'workDir': workdir,
            'imagePullPolicy': image_pull_policy,
            'stdin': boolean,
            'tty': boolean,
            'livenessProbe': capsule_probe,
            'readinessProbe': capsule_probe,
            'startupProbe': capsule_probe,
            'lifecycle': capsule_lifecycle,
            'securityContext': capsule_security_context,
            'registry': container_registry,
        },
        'additionalProperties': False,
        'required': ['image']
    }
}

volume_size = {
    'type': ['number'],
    'pattern': '^[0-9]*$',
    'minLength': 1
}

volume_auto_remove = {
    'type': boolean,
}

volume_uuid = {
    'type': 'string',
    'maxLength': 36,
    'minLength': 36
}

capsule_cinder_volume = {
    'type': 'object',
    'properties': {
        'volumeID': volume_uuid,
        'size': volume_size,
        'autoRemove': boolean,
        # The pod's fsGroup: the volume is chowned to it after mounting, the
        # way a kubelet does, so a workload running as a non-root user can
        # write to its own volume.
        'fsGroup': {'type': ['integer', 'null'], 'minimum': 1},
    },
    'additionalProperties': False,
}

# A file whose content travels with the capsule, for configuration a container
# reads from disk rather than from its environment. The content is base64 so it
# survives binary data and newlines intact.
capsule_file_volume = {
    'type': 'object',
    'properties': {
        'contents': {
            'type': 'string',
            'maxLength': 1048576,
        },
    },
    'additionalProperties': False,
    'required': ['contents'],
}

# A directory that lives and dies with the capsule, shared by every container
# that mounts it. The pod-level scratch space nearly every workload assumes:
# a sidecar writing where another reads, a web server's cache directory, a
# socket two processes meet on.
capsule_empty_dir_volume = {
    'type': 'object',
    'properties': {
        # "Memory" makes it a tmpfs, which is what a caller asking for one
        # wants: speed, and content that never reaches a disk. Anything else
        # is a directory on the node.
        'medium': {'type': ['string', 'null'], 'enum': ['', 'Memory', None]},
        # Bytes. The size of the filesystem for a tmpfs, and for a directory
        # under a runtime in [volume]guest_volume_runtimes; on a node
        # directory nothing here can enforce it, and pretending otherwise
        # would be worse than saying so.
        'sizeLimit': {'type': ['integer', 'null'], 'minimum': 0},
    },
    'additionalProperties': False,
}

# A shared filesystem mounted from an export the claim's provisioner already
# created. shareID lets the node granting itself access do so with the
# request's own token; without it the export must already be mountable.
capsule_nfs_volume = {
    'type': 'object',
    'properties': {
        'export': {'type': 'string', 'minLength': 3, 'maxLength': 1024},
        'shareID': {'type': ['string', 'null'], 'maxLength': 64},
        'fsGroup': {'type': ['integer', 'null'], 'minimum': 1},
    },
    'additionalProperties': False,
    'required': ['export'],
}

capsule_volumes_list = {
    'type': ['array', 'null'],
    'items': {
        'type': 'object',
        'properties': {
            'name': volume_name,
            'cinder': capsule_cinder_volume,
            'file': capsule_file_volume,
            'emptyDir': capsule_empty_dir_volume,
            'nfs': capsule_nfs_volume,
        },
        'additionalProperties': True,
        # Exactly one source. Neither would mount nothing while looking valid;
        # both would leave which one wins up to the order the code happens to
        # check them in.
        'oneOf': [
            {'required': ['name', 'cinder']},
            {'required': ['name', 'file']},
            {'required': ['name', 'emptyDir']},
            {'required': ['name', 'nfs']},
        ],
    }
}

# The same as a container, plus what makes one a native sidecar. Always is the
# only value a pod spec takes here too.
capsule_init_containers_list = copy.deepcopy(capsule_containers_list)
capsule_init_containers_list['items']['properties']['restartPolicy'] = {
    'type': ['string'],
    'enum': ['Always'],
}

# 1.79 -- as a pod writes them. A key of dnsConfig that is not taken is
# refused: ignored, it would be a resolver the capsule is thought to have.
capsule_host_aliases = {
    'type': ['array', 'null'],
    'items': {
        'type': 'object',
        'properties': {
            'ip': {'type': 'string', 'minLength': 2, 'maxLength': 45},
            'hostnames': {
                'type': 'array',
                'minItems': 1,
                'items': {'type': 'string', 'minLength': 1,
                          'maxLength': 253},
            },
        },
        'additionalProperties': False,
        'required': ['ip', 'hostnames'],
    },
}

capsule_dns_config = {
    'type': ['object', 'null'],
    'properties': {
        'options': {
            'type': ['array', 'null'],
            'maxItems': 32,
            'items': {
                'type': 'object',
                'properties': {
                    'name': {
                        'type': 'string',
                        'maxLength': 64,
                        'pattern': r'^[A-Za-z0-9_-]+\Z',
                    },
                    'value': {
                        'type': ['string', 'null'],
                        'maxLength': 10,
                        'pattern': r'^[0-9]+\Z',
                    },
                },
                'additionalProperties': False,
                'required': ['name'],
            },
        },
    },
    'additionalProperties': False,
}

# 1.87 -- where a pod's own address goes in what its containers are started
# with, the caller writes a mark of its own making, and says here what each
# stands for. Made up at random by the caller, 128 bits, so that no text of
# the tenant's is mistaken for one.
capsule_address_placeholders = {
    'type': 'object',
    'patternProperties': {
        '^[0-9a-f]{32}$': {'type': 'string', 'enum': ['podIP', 'podIPs']},
    },
    'additionalProperties': False,
    'maxProperties': 16,
}

capsule_spec = {
    'type': ['object'],
    "properties": {
        "address_placeholders": capsule_address_placeholders,
        "containers": capsule_containers_list,
        # Held to the same fields as a main container. Unlisted, its fields
        # went into the record unchecked, privileged among them.
        "initContainers": capsule_init_containers_list,
        "volumes": capsule_volumes_list,
        "restartPolicy": capsule_restart_policy,
        "terminationGracePeriodSeconds": {'type': ['integer', 'null'],
                                          'minimum': 0},
        "hostAliases": capsule_host_aliases,
        "dnsConfig": capsule_dns_config,
    },
    "additionalProperties": True,
    "required": ['containers']
}

capsule_architecture = {
    'type': ['string', 'null'],
    'enum': ['x86_64', 'aarch64', 'ppc64le', 's390x', 'riscv64',
             'amd64', 'arm64', None],
}

capsule_template = {
    'type': ['object', 'string', 'unicode'],
    "properties": {
        "kind": capsule_kind,
        "capsuleVersion": capsule_version,
        "metadata": capsule_metadata,
        # NOTE(hongbin): property 'restartPolicy' is deprecated but we keep
        # it here for backward-compatibility. Will remove it after the
        # deprecation period.
        "restartPolicy": capsule_restart_policy,
        "spec": capsule_spec,
        "availabilityZone": availability_zone,
        "architecture": capsule_architecture,
        "nets": nets,
        # Alongside nets rather than inside spec, because it is the same kind
        # of thing: what the capsule's port is, not what runs inside it. The
        # spec object mirrors a Kubernetes pod, which has no such field.
        "securityGroups": security_groups,
        # Which runtime handler runs this capsule -- the isolation and rootfs
        # tier. The Capsule object has carried the column since v1.19; the
        # template simply never had a way to say it, so every capsule fell to
        # the node default, an administrator's too. Policy decides whose is
        # taken (capsule:create:runtime); anybody else's is ignored.
        "runtime": runtime,
    },
    "additionalProperties": False,
    "required": ['kind', 'spec', 'metadata']
}

neutron_net_id = {
    'type': ['string', 'null'],
    'minLength': 2,
    'maxLength': 255,
    'pattern': '[a-zA-Z0-9][a-zA-Z0-9_.-]'
}

network_name = {
    'type': ['string', 'null'],
    'minLength': 2,
    'maxLength': 255,
    'pattern': '[a-zA-Z0-9][a-zA-Z0-9_.-]'
}

registry_name = {
    'type': ['string'],
    'minLength': 2,
    'maxLength': 255,
    'pattern': '^[a-zA-Z0-9][a-zA-Z0-9_.-]+$'
}

registry_domain = {
    'type': ['string'],
    'minLength': 1,
}

registry_username = {
    'type': ['string'],
    'minLength': 1,
}

registry_password = {
    'type': ['string'],
    'minLength': 1,
}
