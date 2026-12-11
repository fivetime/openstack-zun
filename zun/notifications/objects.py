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

"""The payloads of zun's versioned notifications.

Modelled on nova's (nova/notifications/objects/instance.py): the payload is
an oslo versioned object, so a consumer reads ``zun_object.name`` and
``zun_object.version`` and knows which fields it holds, and a field that
changes meaning changes the version rather than surprising it. Where a
field has a nova counterpart it has nova's name, so one parser reads
both an instance and a container.

Three kinds of object share these payloads -- a container, a capsule and a
capsule's container -- and the event prefix (``container.``, ``capsule.``,
``capsule.container.``) and ``container_type`` tell them apart, as in the
unversioned notifications.

Differences from nova, each for a reason:

- no flavor: zun has none, so cpu, memory and disk are on the payload;
- ``power_state`` is derived from the state, zun has no power state of its
  own;
- ``capsule_uuid`` and ``children``: a capsule is a pod, and its containers
  are billed through it;
- ``fault`` has no module, function or traceback, and its message is the
  sentence written for the tenant: a notification is read by things outside
  the control plane, and an exception's own text names hosts, paths and
  commands.

Every class here is in the object registry, so its fingerprint is checked
by zun/tests/unit/objects/test_objects.py: change the fields, bump the
version.
"""

from oslo_versionedobjects import fields

from zun.objects import base


class NotificationObject(base.ZunObject):
    """Base of every notification payload object."""
    VERSION = '1.0'

    def __init__(self, **kwargs):
        super(NotificationObject, self).__init__(**kwargs)
        # Built on the fly, so every field would look changed; that is not
        # information, and nova drops it too.
        self.obj_reset_changes(recursive=False)


@base.ZunObjectRegistry.register
class IpPayload(NotificationObject):
    # Version 1.0: Initial version
    VERSION = '1.0'
    fields = {
        # The network's id: zun keeps no network label.
        'label': fields.StringField(nullable=True),
        # Nullable unlike nova's: zun does not record the port's MAC.
        'mac': fields.StringField(nullable=True),
        'meta': fields.DictOfStringsField(),
        'port_uuid': fields.StringField(nullable=True),
        'version': fields.IntegerField(nullable=True),
        'address': fields.StringField(nullable=True),
        'device_name': fields.StringField(nullable=True),
    }


@base.ZunObjectRegistry.register
class HeldPayload(NotificationObject):
    """What a meter counts the object as holding."""
    # Version 1.0: Initial version
    VERSION = '1.0'
    fields = {
        'cpu': fields.FloatField(nullable=True),
        'memory': fields.StringField(nullable=True),
        'disk': fields.IntegerField(nullable=True),
    }


@base.ZunObjectRegistry.register
class ContainerStateUpdatePayload(NotificationObject):
    """nova's InstanceStateUpdatePayload, field for field."""
    # Version 1.0: Initial version
    # Version 1.1: see the fields marked 1.1
    VERSION = '1.1'
    fields = {
        'old_state': fields.StringField(nullable=True),
        'state': fields.StringField(nullable=True),
        'old_task_state': fields.StringField(nullable=True),
        'new_task_state': fields.StringField(nullable=True),
        # 1.1: what brought the change about, so a reader need not work
        # it out of the states. Values are only ever added.
        'reason': fields.StringField(nullable=True),
    }


@base.ZunObjectRegistry.register
class ExceptionPayload(NotificationObject):
    """Why an action failed, in words a tenant may read."""
    # Version 1.0: Initial version
    VERSION = '1.0'
    fields = {
        'exception': fields.StringField(),
        'exception_message': fields.StringField(),
    }


class ContainerPayload(NotificationObject):
    """The fields every container notification carries."""
    fields = {
        'uuid': fields.UUIDField(),
        'display_name': fields.StringField(nullable=True),
        'tenant_id': fields.StringField(nullable=True),
        'user_id': fields.StringField(nullable=True),
        'host': fields.StringField(nullable=True),
        'container_type': fields.StringField(),
        # The capsule a capsule's container belongs to, else None.
        'capsule_uuid': fields.StringField(nullable=True),
        # A capsule's containers, init containers included, else None.
        'children': fields.ListOfStringsField(nullable=True),
        'image': fields.StringField(nullable=True),
        # zun's status, lower-cased: creating, created, running, stopped,
        # paused, restarting, rebuilding, error, deleting, deleted, unknown.
        'state': fields.StringField(nullable=True),
        'task_state': fields.StringField(nullable=True),
        # running, paused, pending, shutdown or nostate.
        'power_state': fields.StringField(),
        'cpu': fields.FloatField(nullable=True),
        'memory': fields.StringField(nullable=True),
        'disk': fields.IntegerField(nullable=True),
        # None when nothing is held: never started, or a first start failed.
        'held': fields.ObjectField('HeldPayload', nullable=True),
        'runtime': fields.StringField(nullable=True),
        'restart_policy': fields.DictOfStringsField(nullable=True),
        'labels': fields.DictOfStringsField(nullable=True),
        'ip_addresses': fields.ListOfObjectsField('IpPayload'),
        'exit_code': fields.IntegerField(nullable=True),
        'status_reason': fields.StringField(nullable=True),
        'created_at': fields.DateTimeField(nullable=True),
        'launched_at': fields.DateTimeField(nullable=True),
        'terminated_at': fields.DateTimeField(nullable=True),
        'updated_at': fields.DateTimeField(nullable=True),
        # 1.1 of the payloads built on this: what the runtime did by
        # itself, when the thing told of happened, and which of this
        # container's changes it is.
        # Strings, because these two are told to the microsecond and a
        # DateTimeField is written to the second: ISO 8601, UTC, `Z`.
        'occurred_at': fields.StringField(nullable=True),
        'finished_at': fields.StringField(nullable=True),
        'restart_count': fields.IntegerField(nullable=True),
        'oom_killed': fields.BooleanField(nullable=True),
        'health': fields.StringField(nullable=True),
        'sequence': fields.IntegerField(nullable=True),
    }


@base.ZunObjectRegistry.register
class ContainerActionPayload(ContainerPayload):
    """An action's start, end or error, and an unasked-for restart."""
    # Version 1.0: Initial version
    # Version 1.1: see the fields marked 1.1
    VERSION = '1.1'
    fields = dict(ContainerPayload.fields, **{
        'fault': fields.ObjectField('ExceptionPayload', nullable=True),
    })


@base.ZunObjectRegistry.register
class ContainerUpdatePayload(ContainerPayload):
    """A state, task state or size that changed, whoever changed it."""
    # Version 1.0: Initial version
    # Version 1.1: see the fields marked 1.1
    VERSION = '1.1'
    fields = dict(ContainerPayload.fields, **{
        'state_update': fields.ObjectField('ContainerStateUpdatePayload'),
    })
