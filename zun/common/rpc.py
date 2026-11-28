# Copyright 2014 Red Hat, Inc.
# All Rights Reserved.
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

__all__ = [
    'init',
    'set_defaults',
    'add_extra_exmods',
    'clear_extra_exmods',
    'get_allowed_exmods',
    'RequestContextSerializer',
    'get_client',
]

import oslo_messaging as messaging
from oslo_serialization import jsonutils as json
from oslo_utils import importutils

from zun.common import context as zun_context
from zun.common import exception
import zun.conf

CONF = zun.conf.CONF

profiler = importutils.try_import("osprofiler.profiler")

TRANSPORT = None
NOTIFICATION_TRANSPORT = None
NOTIFIER = None
VERSIONED_NOTIFIER = None
#: The service a versioned notification says it came from, as nova's
#: publisher_id does (``nova-compute:<host>``). Set by the RPC service a
#: binary starts; the API runs under a WSGI server and never starts one.
BINARY = 'zun-api'
ALLOWED_EXMODS = [
    exception.__name__,
]
EXTRA_EXMODS = []


def init(conf):
    global TRANSPORT, NOTIFICATION_TRANSPORT, NOTIFIER, VERSIONED_NOTIFIER
    exmods = get_allowed_exmods()
    TRANSPORT = messaging.get_rpc_transport(
        conf, allowed_remote_exmods=exmods)
    # A separate transport, because a deployment may want its
    # notifications somewhere other than its RPC -- ceilometer reads a bus
    # that the control plane's own calls have no business sharing.
    NOTIFICATION_TRANSPORT = messaging.get_notification_transport(
        conf, allowed_remote_exmods=exmods)
    serializer = RequestContextSerializer(messaging.JsonPayloadSerializer())
    # As nova does it: each format has a notifier of its own, and the one a
    # deployment did not ask for is the noop driver, so is_enabled() says
    # no and nothing is built for it. The versioned one shares the driver
    # and transport and differs only in its topics.
    fmt = conf.notifications.notification_format
    if fmt == 'versioned':
        NOTIFIER = messaging.Notifier(NOTIFICATION_TRANSPORT,
                                      serializer=serializer, driver='noop')
    else:
        NOTIFIER = messaging.Notifier(NOTIFICATION_TRANSPORT,
                                      serializer=serializer)
    if fmt == 'unversioned':
        VERSIONED_NOTIFIER = messaging.Notifier(
            NOTIFICATION_TRANSPORT, serializer=serializer, driver='noop')
    else:
        VERSIONED_NOTIFIER = messaging.Notifier(
            NOTIFICATION_TRANSPORT, serializer=serializer,
            topics=conf.notifications.versioned_notifications_topics)


def get_notifier(service=None, host=None, publisher_id=None):
    """A notifier for one service, or None when nothing would be sent.

    None before init(), and None when no notification driver is
    configured -- oslo.messaging's default. A caller holding None builds
    no payload and reads nothing to put in one: a deployment that does not
    listen pays nothing for being told. A container is still created on a
    deployment that does not listen for the fact.
    """
    if NOTIFIER is None or not NOTIFIER.is_enabled():
        return None
    if publisher_id is None:
        publisher_id = '%s.%s' % (service or 'zun', host or CONF.host)
    return NOTIFIER.prepare(publisher_id=publisher_id)


def get_versioned_notifier(host=None):
    """The versioned notifier, or None when nothing would be sent.

    The publisher is ``<binary>:<host>``, the shape nova's versioned
    notifications have, so one consumer can parse both.
    """
    if VERSIONED_NOTIFIER is None or not VERSIONED_NOTIFIER.is_enabled():
        return None
    return VERSIONED_NOTIFIER.prepare(
        publisher_id='%s:%s' % (BINARY, host or CONF.host))


def set_defaults(control_exchange):
    messaging.set_transport_defaults(control_exchange)


def add_extra_exmods(*args):
    EXTRA_EXMODS.extend(args)


def clear_extra_exmods():
    del EXTRA_EXMODS[:]


def get_allowed_exmods():
    return ALLOWED_EXMODS + EXTRA_EXMODS


class JsonPayloadSerializer(messaging.NoOpSerializer):
    @staticmethod
    def serialize_entity(context, entity):
        return json.to_primitive(entity, convert_instances=True)


class RequestContextSerializer(messaging.Serializer):

    def __init__(self, base):
        self._base = base

    def serialize_entity(self, context, entity):
        if not self._base:
            return entity
        return self._base.serialize_entity(context, entity)

    def deserialize_entity(self, context, entity):
        if not self._base:
            return entity
        return self._base.deserialize_entity(context, entity)

    def serialize_context(self, context):
        return context.to_dict()

    def deserialize_context(self, context):
        return zun_context.RequestContext.from_dict(context)


class ProfilerRequestContextSerializer(RequestContextSerializer):
    def serialize_context(self, context):
        _context = super(ProfilerRequestContextSerializer,
                         self).serialize_context(context)

        prof = profiler.get()
        if prof:
            trace_info = {
                "hmac_key": prof.hmac_key,
                "base_id": prof.get_base_id(),
                "parent_id": prof.get_id()
            }
            _context.update({"trace_info": trace_info})

        return _context

    def deserialize_context(self, context):
        trace_info = context.pop("trace_info", None)
        if trace_info:
            profiler.init(**trace_info)

        return super(ProfilerRequestContextSerializer,
                     self).deserialize_context(context)


def get_client(target, serializer=None, timeout=None):
    assert TRANSPORT is not None
    return messaging.get_rpc_client(
        TRANSPORT, target, serializer=serializer,
        timeout=timeout)
