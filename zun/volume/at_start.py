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


"""Volumes attached when their container starts (API 1.72).

Attached at the create, a volume is held by a container that has not run
yet, and one cannot be created while another holds the volume. Replacing a
container is done in that order everywhere: the new one is created, the old
one is stopped and removed, the new one is started. So a mount can ask to be
attached at the start. Until then it is a mapping with no connection, and the
volume may be anybody's -- nothing here may touch it on this mapping's
account.

The other end of it (2026-12-21): once such a container has stopped, the
volume is let go again and waits for the next start, as docker unmounts a
volume when its container exits and mounts it when it starts (moby,
daemon/start.go, Cleanup). A client that replaces a container by stopping
the old one, starting the new one and only then removing the old one --
Portainer's recreate -- was refused the start otherwise: the stopped one
held the volume. The mapping stays, so the container still has its volume;
whether that keeps the volume from being deleted meanwhile is for whoever
made the container to see to, as it is before the first start.

What was asked is kept in the volume record's contents, where a Cinder
volume's other options are: a field of its own would change the version of an
object that nodes not upgraded yet read.
"""

from cinderclient import exceptions as cinder_exception
from oslo_serialization import jsonutils

from zun.common import consts
from zun.common import exception
from zun import objects
from zun.volume import cinder_api

OPTIONS = {'attach': 'start'}


def options():
    return jsonutils.dumps(OPTIONS)


def asked(volmap):
    if volmap.volume_provider != 'cinder' or not volmap.contents:
        return False
    try:
        found = jsonutils.loads(volmap.contents)
    except ValueError:
        return False
    return (isinstance(found, dict) and
            found.get('attach') == OPTIONS['attach'])


def waiting(volmap):
    """Whether it is to be attached by a start that has not come yet."""
    return asked(volmap) and not volmap.connection_info


def attached_of(context, container):
    """Those of `container` a start attached, which a stop may let go."""
    return [volmap for volmap in objects.VolumeMapping.list_by_container(
        context, container.uuid)
        if asked(volmap) and volmap.connection_info]


def waiting_of(context, container):
    return [volmap for volmap in objects.VolumeMapping.list_by_container(
        context, container.uuid) if waiting(volmap)]


def refuse_if_held(context, container):
    """Refuse a start whose volume something else holds, before it begins.

    One on its way out is not in the way: its volume is released as it is
    deleted, and the node waits for that.
    """
    volmaps = waiting_of(context, container)
    if not volmaps:
        return
    cinder = cinder_api.CinderAPI(context)
    for volmap in volmaps:
        try:
            volume = cinder.get(volmap.cinder_volume_id)
        except cinder_exception.NotFound:
            raise exception.VolumeNotFound(volume=volmap.cinder_volume_id)
        if volume.multiattach:
            continue
        for attachment in volume.attachments or []:
            if not _leaving(context, attachment.get('server_id')):
                raise exception.VolumeInUse(volume=volume.id)


def _leaving(context, holder):
    if not holder:
        return False
    try:
        container = objects.Container.get_by_uuid(context, holder)
    except exception.ContainerNotFound:
        # A server, a capsule: not for us to say it is going.
        return False
    return (container.status in (consts.DELETING, consts.DELETED) or
            container.task_state == consts.CONTAINER_DELETING)
