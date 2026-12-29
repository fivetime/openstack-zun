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

"""Telling the rest of the cloud what happened to a container.

zun has kept its lifecycle to itself: the hook for it has been in
wrap_exception since the beginning with nothing passed to it, so ceilometer
has had nothing to meter and every consumer that wanted to know a container
existed has had to poll for it.

The payload carries what a bill is computed from -- how much was asked for
and for how long -- rather than everything known about a container. A
notification is read by things that were not written alongside it, so it
should be small and stable, and anything a consumer needs beyond this can
be fetched with the uuid.

Three kinds of object, three event prefixes, so a consumer can subscribe
to and account for each on its own and never count one twice:

- a container: ``container.*``
- a capsule: ``capsule.*`` -- its allocation follows k8s (the larger of its
  containers' sum and each init container), so it is not the sum of its
  children; the payload names the children and says how it was worked out;
- a capsule's container (init containers included): ``capsule.container.*``
  -- names its capsule and says its allocation is counted there.

Every payload carries ``occurred_at``, when the thing happened, so a
consumer timestamps a sample with it rather than with when the message
arrived; a message delivered twice then says the same thing twice. Stop
and delete carry the last reading taken before the work, so a container
gone between two polls still accounts for what it used.

Nothing here is built when no notification driver is configured.

Two formats, as nova has, chosen by [notifications] notification_format:
the unversioned dicts above, on [oslo_messaging_notifications] topics, and
versioned ones (zun/notifications/objects.py) on
[notifications] versioned_notifications_topics. Each call here sends
whichever the deployment asked for; the unversioned ones are unchanged by
the versioned ones existing, because ceilometer bills from them.
"""

import contextlib
import datetime

from oslo_log import log as logging
from oslo_utils import timeutils

from zun.common import consts
from zun.common.i18n import _
from zun.common import rpc
from zun.compute import reasons

LOG = logging.getLogger(__name__)

SERVICE = 'zun'


PAYLOAD_VERSION = '2.0'

_KIND = {
    consts.TYPE_CONTAINER: 'container',
    consts.TYPE_CAPSULE: 'capsule',
    consts.TYPE_CAPSULE_CONTAINER: 'capsule_container',
    consts.TYPE_CAPSULE_INIT_CONTAINER: 'capsule_init_container',
}

_PREFIX = {
    'container': 'container',
    'capsule': 'capsule',
    'capsule_container': 'capsule.container',
    'capsule_init_container': 'capsule.container',
}

#: How a capsule's allocation is worked out, carried with it so a reader
#: knows it cannot be rebuilt by adding up the children.
CAPSULE_ALLOCATION_BASIS = 'max(sum(containers), max(init_containers))'


def enabled():
    """Whether anything would be sent: a caller skips reading for it."""
    return rpc.get_notifier(service=SERVICE) is not None


def _stamp(value):
    """A record's time as ISO 8601 UTC."""
    if not value:
        return None
    if not hasattr(value, 'isoformat'):
        return str(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value.isoformat()


def _kind(container):
    return _KIND.get(getattr(container, 'container_type', None), 'container')


def _event_type(container, event, phase=None):
    event_type = '%s.%s' % (_PREFIX[_kind(container)], event)
    return '%s.%s' % (event_type, phase) if phase else event_type


def _children(capsule):
    return list(capsule.containers or []) + list(capsule.init_containers or [])


def _capsule_of(context, child):
    """The capsule a capsule container belongs to, or None."""
    from zun import objects
    try:
        found = objects.Capsule.list(context, limit=1,
                                     filters={'id': child.capsule_id})
    except Exception as exc:                                # noqa: BLE001
        LOG.debug('no capsule for %s: %s', child.uuid, exc)
        return None
    return found[0] if found else None


def _capsule_uuid_of(context, child):
    """The uuid of the capsule a capsule container belongs to, or None."""
    found = _capsule_of(context, child)
    return found.uuid if found is not None else None


def allocation_counts(obj):
    """Whether what this object holds counts as held, for a reader.

    Not whether it runs: a stopped container keeps its room on the node.
    Left out are the first start, which nobody has had any use of yet, and
    a first start that failed, whose create gave the allocation back though
    the record keeps its host. A delete under way says nothing by itself, so
    it goes by the same question.
    """
    if obj.status == consts.DELETED:
        return False
    if obj.status not in (consts.CREATING, consts.ERROR, consts.DELETING):
        return True
    members = [obj]
    if _kind(obj) == 'capsule':
        # A member started is enough: an init container is the workload
        # already, however long it goes on failing.
        members += _children(obj)
    return any(m.started_at for m in members)


def held(obj):
    """What a meter should count this object as holding, or None.

    Separate from cpu, memory and disk, which describe the object whatever
    it holds: a reader of the notification still wants to know what was
    asked for by something that never started.
    """
    if not allocation_counts(obj):
        return None
    return {'cpu': obj.cpu, 'memory': obj.memory, 'disk': obj.disk}


def _payload(container, capsule_uuid=None, context=None):
    """The fields a meter is built from."""
    kind = _kind(container)
    payload = {
        'payload_version': PAYLOAD_VERSION,
        'container_type': kind,
        'occurred_at': timeutils.utcnow(with_timezone=True).isoformat(),
        'uuid': container.uuid,
        'name': container.name,
        'user_id': container.user_id,
        'tenant_id': container.project_id,
        'project_id': container.project_id,
        'host': container.host,
        'image': container.image,
        'status': container.status,
        'task_state': container.task_state,
        'cpu': container.cpu,
        'memory': container.memory,
        'disk': container.disk,
        'runtime': getattr(container, 'runtime', None),
        'created_at': _stamp(container.created_at),
        'started_at': _stamp(container.started_at),
        'labels': container.labels,
    }
    if kind in ('container', 'capsule'):
        payload['held'] = held(container)
    if kind == 'capsule':
        payload['children'] = [c.uuid for c in _children(container)]
        payload['allocation_basis'] = CAPSULE_ALLOCATION_BASIS
    elif kind in ('capsule_container', 'capsule_init_container'):
        if capsule_uuid is None and context is not None:
            capsule_uuid = _capsule_uuid_of(context, container)
        payload['capsule_uuid'] = capsule_uuid
        payload['allocation_included_in_parent'] = True
    return payload


@contextlib.contextmanager
def lifecycle(context, container, event, host=None, extra=None,
              end_extra=None, legacy=True):
    """Wrap an operation so its notification is a start/end/error whole.

    Entering sends `.start`, leaving cleanly sends `.end`, and leaving by
    exception sends `.error` before the exception continues -- so the
    three phases stay in step and no path can send one without the
    others. The same shape nova gives every action.

    Driver-agnostic on purpose: the container handed in is a Container or
    a Capsule, and neither this nor the caller knows or cares which
    runtime is underneath. The place to describe what happened to a
    container is above the driver, not inside each one.

    `legacy` False sends the versioned notifications alone: an action the
    unversioned ones never covered stays out of them, so what ceilometer
    reads is what it was written against.
    """
    notify(context, container, event, 'start', host=host, extra=extra,
           legacy=legacy)
    try:
        yield
    except Exception as exc:
        notify_error(context, container, event, exc, host=host,
                     legacy=legacy)
        raise
    notify(context, container, event, 'end', host=host,
           extra=dict(extra or {}, **(end_extra or {})), legacy=legacy)


def notify_state_change(context, container, changes, before=None):
    """A container's state changed, whoever changed it.

    Sent from save(), so it fires for a status a compute node synced back
    after the container stopped on its own as readily as for one an
    operation set -- which is the event a bill needs and the lifecycle
    pairs alone do not carry: a container that exited by itself sends no
    `.end` for anything. nova's instance.update.

    `changes` is what obj_get_changes returned; a move of status,
    task_state, cpu, memory or disk is worth a message -- the first two
    for the lifecycle a container reaches on its own, the last three
    because a resize changes what it costs. A container that exited by
    itself, or was resized, both come through here without any operation
    having sent a lifecycle pair.

    `before` is the row's status, task_state and container_id as they were
    just before this save wrote it, or None when they could not be had;
    only the versioned update carries them.
    """
    changed = [k for k in ('status', 'task_state', 'cpu', 'memory', 'disk')
               if k in changes]
    if (changed or any(k in changes for k in _RUNTIME_FIELDS)) and \
            _moved(container, changes, before):
        _versioned_update(context, container, changes, before)
    if 'container_id' in changes:
        _versioned_restart(context, container, before)
    if not changed:
        return
    notifier = rpc.get_notifier(service=SERVICE, host=container.host)
    if notifier is None:
        return
    payload = _payload(container, context=context)
    # Which fields moved, so a consumer can tell a status change from a
    # resize without diffing; the new values are already in the payload.
    # obj_get_changes carries new values, not old, so no before-state is
    # claimed here.
    payload['changed'] = changed
    try:
        notifier.info(context, _event_type(container, 'update'), payload)
    except Exception as exc:
        LOG.warning('could not send %s for %s: %s',
                    _event_type(container, 'update'), container.uuid, exc)


def notify(context, container, event, phase=None, host=None, extra=None,
           children_extra=None, legacy=True):
    """Send one lifecycle notification.

    Never raises. A container that was created must not be reported as
    having failed because the notification bus was busy, and a deployment
    with nothing listening should not pay for that in errors.

    A capsule's create and delete end also announce each of its
    containers (``capsule.container.*``), which are created and removed
    with it and never on their own; `children_extra` carries per-child
    additions by uuid (their last readings, on delete).
    """
    if phase is not None:
        _versioned_action(context, container, event, phase, host=host)
    if not legacy:
        return
    notifier = rpc.get_notifier(service=SERVICE, host=host)
    if notifier is None:
        return
    _send(context, notifier, container, _event_type(container, event, phase),
          extra=extra)
    if (_kind(container) == 'capsule' and phase == 'end' and
            event in ('create', 'delete')):
        for child in _children(container):
            _send(context, notifier, child,
                  _event_type(child, event, phase),
                  extra=(children_extra or {}).get(child.uuid),
                  capsule_uuid=container.uuid)


def _send(context, notifier, container, event_type, extra=None,
          capsule_uuid=None):
    payload = _payload(container, capsule_uuid=capsule_uuid, context=context)
    if extra:
        payload.update(extra)
    try:
        notifier.info(context, event_type, payload)
    except Exception as exc:
        LOG.warning('could not send %s for %s: %s',
                    event_type, container.uuid, exc)


def notify_error(context, container, event, exc, host=None, legacy=True):
    """The error half of a start/end pair.

    Sent as an error so a consumer can tell a container that failed from
    one that was never attempted, which a missing `.end` alone does not.
    """
    _versioned_action(context, container, event, 'error', host=host,
                      exc=exc)
    if not legacy:
        return
    notifier = rpc.get_notifier(service=SERVICE, host=host)
    if notifier is None:
        return
    payload = _payload(container, context=context)
    payload['reason'] = str(exc)
    event_type = _event_type(container, event, 'error')
    try:
        notifier.error(context, event_type, payload)
    except Exception as send_error:
        LOG.warning('could not send %s for %s: %s',
                    event_type, container.uuid, send_error)


# --- versioned -------------------------------------------------------------
#
# Built only when a versioned notifier is enabled, and never raising, for
# the same reasons as above. Every action with a phase is sent; the bare
# unversioned `rebuilt` is not, because the start it happens in already
# sends start.end, and a restart nobody asked for is found in save().

#: nova's power states, as near as a container comes to one.
_POWER_STATE = {
    consts.RUNNING: 'running',
    consts.PAUSED: 'paused',
    consts.CREATING: 'pending',
    consts.RESTARTING: 'pending',
    consts.REBUILDING: 'pending',
    consts.CREATED: 'shutdown',
    consts.STOPPED: 'shutdown',
    consts.DELETED: 'shutdown',
}

#: What a failed action is said to have been when the error has no
#: sentence written for a tenant.
_NOT_DONE = {
    'create': reasons.NOT_CREATED,
    'start': reasons.NOT_STARTED,
    'delete': reasons.NOT_DELETED,
    'rebuild': reasons.NOT_REBUILT,
    'stop': _('The container could not be stopped'),
    'reboot': _('The container could not be restarted'),
    'kill': _('The container could not be killed'),
    'pause': _('The container could not be paused'),
    'unpause': _('The container could not be unpaused'),
    'resize': _('The container could not be resized'),
}


def _lower(value):
    return value.lower() if value else None


def power_state(status):
    """nova's power_state for a container in this status."""
    return _POWER_STATE.get(status, 'nostate')


def _when(value):
    """A record's time as an aware UTC datetime, or None."""
    if not value or not hasattr(value, 'tzinfo'):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value


def _held(container, field):
    """A field's value, or None for one this copy was not given.

    A copy built by hand or come from an older node has fields it was
    never handed, and reading one of those is an error, not a None.
    """
    try:
        if not container.obj_attr_is_set(field):
            return None
    except AttributeError:
        pass
    return getattr(container, field, None)


def _precisely(value):
    """A time as ISO 8601 UTC to the microsecond, or None."""
    if not value or not hasattr(value, 'strftime'):
        return None
    if value.tzinfo is not None:
        value = value.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return value.strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def _device_names(container):
    """Port id -> the host-side interface the CNI plugin made for it.

    Only a sandbox made through CNI has one on the record: the VIF it was
    plugged with names the interface, and the plugin creates it by that
    name. A container on the docker path is wired by kuryr, which keeps no
    such record, so it has none to give.
    """
    try:
        # The VIF nests os-vif's network, subnet and address objects, and
        # reading it back needs their classes registered. zun-compute has
        # them through the network driver; zun-api, which sends the update
        # for a delete it accepts, imports none of them.
        import os_vif.objects
        os_vif.objects.register_all()
        from zun.cni import utils as cni_utils
        vifs = cni_utils.get_vifs(container) if getattr(
            container, 'cni_metadata', None) else {}
        return {vif.id: vif.vif_name for vif in vifs.values()
                if getattr(vif, 'vif_name', None)}
    except Exception as exc:                                # noqa: BLE001
        LOG.debug('no interface names for %s: %s', container.uuid, exc)
        return {}


def _ip_addresses(container):
    from zun.notifications import objects as payloads
    found = []
    names = None
    for network, addrs in (getattr(container, 'addresses', None) or
                           {}).items():
        for addr in addrs or []:
            if names is None:
                names = _device_names(container)
            found.append(payloads.IpPayload(
                label=network, mac=addr.get('mac_addr'),
                # Recorded from Neutron's answer when the port was made.
                meta=({'subnet_id': addr['subnet_id']}
                      if addr.get('subnet_id') else {}),
                port_uuid=addr.get('port'), version=addr.get('version'),
                address=addr.get('addr'),
                device_name=names.get(addr.get('port'))))
    return found


def _versioned_fields(context, container, parent=None):
    from zun.notifications import objects as payloads
    kind = _kind(container)
    holding = held(container)
    capsule = kind == 'capsule'
    member = kind in ('capsule_container', 'capsule_init_container')
    if member and parent is None and context is not None:
        parent = _capsule_of(context, container)
    host = container.host
    if member and not host and parent is not None:
        # A member's record has no host of its own -- one with a host would
        # be taken for a container of that node's and synced as one -- but
        # it runs where its capsule's sandbox does.
        host = parent.host
    capsule_uuid = parent.uuid if parent is not None else None
    return {
        'uuid': container.uuid,
        'display_name': container.name,
        'tenant_id': container.project_id,
        'user_id': container.user_id,
        'host': host,
        'container_type': kind,
        'capsule_uuid': capsule_uuid if member else None,
        'children': ([c.uuid for c in _children(container)]
                     if capsule else None),
        'image': container.image,
        'state': _lower(container.status),
        'task_state': container.task_state,
        'power_state': power_state(container.status),
        'cpu': container.cpu,
        'memory': (str(container.memory)
                   if container.memory is not None else None),
        'disk': container.disk,
        'held': (payloads.HeldPayload(
            cpu=holding['cpu'],
            memory=(str(holding['memory'])
                    if holding['memory'] is not None else None),
            disk=holding['disk']) if holding else None),
        'runtime': getattr(container, 'runtime', None),
        'restart_policy': getattr(container, 'restart_policy', None),
        'labels': container.labels,
        'ip_addresses': _ip_addresses(container),
        'exit_code': getattr(container, 'exit_code', None),
        # Already only sentences written for a tenant: see reasons.py.
        'status_reason': getattr(container, 'status_reason', None),
        'created_at': _when(container.created_at),
        'launched_at': _when(container.started_at),
        'terminated_at': None,
        'updated_at': _when(getattr(container, 'updated_at', None)),
        # When the thing told of happened; whoever builds the payload
        # for something the runtime did puts the runtime's time here.
        'occurred_at': _precisely(timeutils.utcnow()),
        'finished_at': _precisely(_held(container, 'finished_at')),
        'restart_count': _held(container, 'restart_count'),
        'oom_killed': _held(container, 'oom_killed'),
        'health': _held(container, 'health'),
        'sequence': _held(container, 'sequence'),
    }


def _gone():
    """What a delete.end says, whatever the copy it was sent from holds.

    That copy was read before the delete and still says Deleting; the row
    is gone by the time the end is sent, and nothing is held any more.
    """
    return {'state': _lower(consts.DELETED), 'task_state': None,
            'power_state': power_state(consts.DELETED), 'held': None,
            'terminated_at': timeutils.utcnow(with_timezone=True)}


def _emit(context, container, event_type, payload, priority='info'):
    notifier = rpc.get_versioned_notifier()
    if notifier is None:
        return
    payload.obj_reset_changes(recursive=True)
    getattr(notifier, priority)(context, event_type,
                                payload.obj_to_primitive())


def _versioned_action(context, container, event, phase, host=None,
                      exc=None):
    if rpc.get_versioned_notifier() is None:
        return
    from zun.notifications import objects as payloads
    try:
        fault = None
        if exc is not None:
            fault = payloads.ExceptionPayload(
                exception=exc.__class__.__name__,
                exception_message=str(reasons.for_tenant(
                    exc, _NOT_DONE.get(event, reasons.NOT_CREATED))))
        found = _versioned_fields(context, container)
        if event == 'delete' and phase == 'end':
            found.update(_gone())
        payload = payloads.ContainerActionPayload(fault=fault, **found)
        _emit(context, container, _event_type(container, event, phase),
              payload, priority='error' if phase == 'error' else 'info')
        if (_kind(container) == 'capsule' and phase == 'end' and
                event in ('create', 'delete')):
            for child in _children(container):
                found = _versioned_fields(context, child, parent=container)
                if event == 'delete':
                    found.update(_gone())
                payload = payloads.ContainerActionPayload(fault=None, **found)
                _emit(context, child, _event_type(child, event, phase),
                      payload)
    except Exception as send_error:                         # noqa: BLE001
        LOG.warning('could not send versioned %s for %s: %s',
                    _event_type(container, event, phase), container.uuid,
                    send_error)


def _moved(container, changes, before):
    """Whether a save changed anything a versioned update reports.

    A field that was set counts as changed even when it was set to what
    it already held, and a show writes back every status it reads: a
    tenant polling a running container would send a running -> running
    update on every poll. The row as it was is the judge of that; without
    it, every change is taken at its word. A resize always counts -- the
    row's sizes are not kept from before the write -- and so does a new
    exit code, which a consumer tells a crash from a clean exit by.
    """
    if before is None:
        return True
    if any(k in changes for k in ('cpu', 'memory', 'disk')):
        return True
    return (container.status != before.get('status') or
            container.task_state != before.get('task_state') or
            any(k in changes and _held(container, k) != before.get(k)
                for k in _RUNTIME_FIELDS))


#: What the runtime does to a container by itself, each a change worth a
#: message: it ended, it was started again, its healthcheck concluded
#: something else.
_RUNTIME_FIELDS = ('exit_code', 'restart_count', 'oom_killed', 'health')

#: Why a container's state changed. A reader takes a value it does not
#: know for none, so values are added and never given another meaning.
REASON_OPERATION = 'operation'      # somebody asked for it
REASON_EXITED = 'exited'            # its process ended by itself
REASON_OOM = 'oom'                  # ... for want of memory
REASON_RESTARTING = 'restarting'    # ended, the runtime about to restart it
REASON_RESTARTED = 'restarted'      # started again by the runtime
REASON_HEALTH = 'health'            # its healthcheck concluded otherwise

_UP = (consts.RUNNING, consts.RESTARTING, consts.PAUSED)

#: The operations that do nothing to a container's process.
_BESIDE_THE_PROCESS = frozenset((
    consts.NETWORK_ATTACHING, consts.NETWORK_DETACHING,
    consts.SG_ADDING, consts.SG_REMOVING))


def reason_for(container, before, changes=()):
    """Which of the above a save was, or None.

    An operation holds a task state while it works, before the write or
    after it, and what the process does under one is the operation's
    doing: a stop that ends the process is a stop, not an exit. That it
    is judged from the row as it was under the write's own lock is what
    keeps the two apart -- a stop that has finished has already written
    Stopped, and a look at the runtime afterwards finds nothing changed.
    """
    if not before:
        return None
    tasks = {container.task_state, before.get('task_state')} - {None}
    if not tasks:
        return _by_itself(container, before)
    if tasks <= _BESIDE_THE_PROCESS and any(
            k in changes for k in ('status',) + _RUNTIME_FIELDS):
        # What the process did meanwhile it did by itself. Told as the
        # operation's, a healthcheck that concluded something while a
        # network was taken off was never heard of (production,
        # 2026-12-29). Only from a write of it: the operation's own copy
        # of the record is from before, and differs without being news.
        return _by_itself(container, before) or REASON_OPERATION
    return REASON_OPERATION


def _by_itself(container, before):
    """What the runtime did to a container between two looks, or None."""
    was, now = before.get('status'), container.status
    restarts = _held(container, 'restart_count') or 0
    counted = restarts > (before.get('restart_count') or 0)
    started = _held(container, 'started_at')
    finished = _held(container, 'finished_at')
    ended = finished is not None and _differ(finished,
                                             before.get('finished_at'))
    # The last ending anybody recorded: this copy's or the row's. A
    # writer working from an old look has the older of the two.
    last = max((_plain(s) for s in (finished, before.get('finished_at'))
                if s is not None), default=None)
    if was == now == consts.RUNNING:
        # Running at one look and running at the next. It was restarted
        # between only if the run it is on began after the last one
        # ended. The runtime counts a restart when it decides on it,
        # before the next run is up, and a look in that moment finds one
        # more restart and the old run's start: told as a restart, it
        # was one restart more than there were, timed when the container
        # was first started (production, 2026-12-11: three for two).
        again = _differ(started, before.get('started_at')) and \
            _after(started, last)
        if again and (counted or restarts):
            return REASON_RESTARTED
        if counted or (ended and restarts):
            return REASON_RESTARTING if ended else None
    elif counted and now == consts.RUNNING:
        return REASON_RESTARTED
    if was in _UP and now == consts.RESTARTING and was != now:
        # Unless that this run ended has been told already.
        return REASON_RESTARTING if ended or not finished else None
    if was in _UP and now == consts.STOPPED:
        return (REASON_OOM if _held(container, 'oom_killed')
                else REASON_EXITED)
    if now == consts.DELETED and ended:
        # Made to be removed when it ended, and the runtime has: no
        # operation deleted it, and this is the write that says when its
        # process ended. It went from running to deleted with no reason
        # given, and a listener heard of no exit at all (production,
        # 2026-12-11: `docker run --rm` left no die in `docker events`).
        return REASON_EXITED
    if was in (consts.STOPPED, consts.RESTARTING) and now == consts.RUNNING:
        # Up again only if this run began after it was last seen to end.
        # A writer with an old look at the runtime -- the periodic sync
        # on a busy node -- wrote Running over a container that had
        # since stopped, and that was told as a restart nobody had made
        # (production, 2026-12-11). The record is put right at the next
        # look; what is told should not need putting right.
        return REASON_RESTARTED if _after(started, last) else None
    if was == now and _held(container, 'health') != before.get('health'):
        return REASON_HEALTH
    return None


def _plain(stamp):
    return stamp.replace(tzinfo=None) if getattr(
        stamp, 'tzinfo', None) else stamp


def _differ(one, other):
    return _plain(one) != _plain(other)


def _after(started, finished):
    """Whether a run that started then began after an ending then."""
    if started is None:
        return False
    return finished is None or _plain(started) > _plain(finished)


def _occurred_at(container, reason):
    """When what a reason names happened, by the runtime's clock."""
    if reason in (REASON_EXITED, REASON_OOM, REASON_RESTARTING):
        return _precisely(_held(container, 'finished_at'))
    if reason == REASON_RESTARTED:
        return _precisely(_held(container, 'started_at'))
    return None


def _versioned_update(context, container, changes, before):
    if rpc.get_versioned_notifier() is None:
        return
    from zun.notifications import objects as payloads
    before = before or {}
    try:
        reason = reason_for(container, before, changes)
        found = _versioned_fields(context, container)
        found['occurred_at'] = (_occurred_at(container, reason) or
                                found['occurred_at'])
        payload = payloads.ContainerUpdatePayload(
            state_update=payloads.ContainerStateUpdatePayload(
                old_state=_lower(before.get('status')),
                state=_lower(container.status),
                old_task_state=before.get('task_state'),
                new_task_state=container.task_state,
                reason=reason),
            **found)
        _emit(context, container, _event_type(container, 'update'), payload)
    except Exception as send_error:                         # noqa: BLE001
        LOG.warning('could not send versioned %s for %s: %s',
                    _event_type(container, 'update'), container.uuid,
                    send_error)


def _versioned_restart(context, container, before):
    """A container the runtime replaced without anyone asking.

    The record names one runtime container; when that changes from one to
    another outside any operation, the restart policy or a liveness probe
    replaced it -- in whichever driver, which is why this is decided here.
    A create, a start, a reboot or a rebuild changes it too, but holds a
    task state while it does, and sends its own action.
    """
    if not before or not before.get('container_id'):
        return
    if (not container.container_id or
            container.container_id == before.get('container_id')):
        return
    if container.task_state is not None or before.get('task_state'):
        return
    if rpc.get_versioned_notifier() is None:
        return
    from zun.notifications import objects as payloads
    try:
        payload = payloads.ContainerActionPayload(
            fault=None, **_versioned_fields(context, container))
        _emit(context, container, _event_type(container, 'restart'),
              payload)
    except Exception as send_error:                         # noqa: BLE001
        LOG.warning('could not send versioned %s for %s: %s',
                    _event_type(container, 'restart'), container.uuid,
                    send_error)
