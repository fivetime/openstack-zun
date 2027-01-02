#    Copyright 2016 IBM Corp.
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

import contextlib
import copy
import datetime
import functools
import itertools
import math
import os
import threading
import time

from oslo_concurrency import lockutils
from oslo_db import exception as db_exc
from oslo_log import log as logging
import oslo_messaging as messaging
from oslo_service import periodic_task
from oslo_utils import excutils
from oslo_utils import timeutils
from oslo_utils import uuidutils

from zun.common import consts
from zun.common import context
from zun.common import exception
from zun.common.i18n import _
from zun.common import utils
from zun.common.utils import translate_exception
from zun.common.utils import wrap_container_event
from zun.common.utils import wrap_exception
from zun.compute import compute_node_tracker
from zun.compute import container_actions
from zun.compute import identity
from zun.compute import in_parts
from zun.compute import move
from zun.compute import node_files
from zun.compute import notifications
from zun.compute import reasons
from zun.compute import records
from zun.compute import rpcapi as compute_rpcapi
from zun.compute import runtime_watch
import zun.conf
from zun.container import driver as driver_module
from zun.container import exec_output
from zun.db import api as dbapi
from zun.image import cache as image_cache
from zun.image import driver as img_driver
from zun.image.glance import driver as glance
from zun.image import guard as image_guard
from zun.network import neutron
from zun import objects
from zun.objects import container as container_objects
from zun.scheduler.client import report
from zun.volume import at_start
from zun.volume import left_behind
from zun.volume import storage_network
from zun.volume import storage_tls
from zun.websocket import console_token

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)


#: How often the reporting tasks wake to ask whether their interval has
#: passed. Not the interval itself -- that is read at runtime, because a
#: decorator's arguments are fixed when the class is defined and the
#: config file has not been read by then.
#: How often the reporting tasks are *asked* whether they are due. It
#: has to be at least as fine as the shortest interval they can be
#: configured with, because `_due` can only answer on a tick: with a
#: coarser one, `report_interval = 15` silently became 30 and any
#: setting below the tick was rounded up to it. Reading the interval at
#: runtime instead of in the decorator fixes half of this problem; this
#: is the other half. A tick that is not due returns immediately, so the
#: only cost of a fine one is the asking.
_REPORT_TICK = 5

# Seconds a file has to go unwritten before a sweep looks at whose it is.
ORPHAN_FILE_MIN_AGE = 3600


def _names_a_registry(repository):
    """Whether the target says where the image should live.

    docker's own rule for telling a registry from a path: the first
    element is one only if it looks like a host -- it has a dot or a
    port. `myteam/app` is a path; `harbor.example.com/app` is not.
    """
    if not repository:
        return False
    head = str(repository).split('/')[0]
    return '.' in head or ':' in head


def _credential_for(context, repository, container):
    """The credential for where the image is going, not where it came from.

    A container pulled from a registry the tenant logged in to
    themselves carries that registry, and offering that host's
    credential to another one is refused -- as `malformed HTTP
    Authorization header`, which names neither the host nor the
    credential and reads like a broken client.

    So a credential is used only for the host it belongs to. Having
    none for the target means an anonymous push, which fails as
    `unauthorized` and says what is actually wrong.

    The container's own project, and among several for the host the
    newest: a credential re-made after a rotation sits beside the copy
    a login left before it, and the first row the query returned was
    the old one -- every push after the rotation went out with a secret
    the registry no longer knew (2026-09-16).
    """
    host = repository.split('/')[0]
    if container.registry and container.registry.domain == host:
        return container.registry
    try:
        found = objects.Registry.list(
            context, filters={'domain': host,
                              'project_id': container.project_id})
    except Exception as exc:                                # noqa: BLE001
        LOG.warning('could not look up a credential for %s: %s', host, exc)
        return None
    if found:
        return max(found, key=_credential_age)
    LOG.info('no credential for %s; pushing anonymously', host)
    return None


def _credential_age(registry):
    """When the credential was last given, for choosing the newest."""
    stamp = getattr(registry, 'updated_at', None) or \
        getattr(registry, 'created_at', None)
    return stamp.timestamp() if stamp is not None else 0


def _image_id_of(committed):
    """The id the runtime answered a commit with, however it wrapped it."""
    if isinstance(committed, dict):
        return committed.get('Id') or committed.get('id') or ''
    return str(committed or '')


class Manager(periodic_task.PeriodicTasks):
    """Manages the running containers."""

    #: When each reporting task last ran, by name. The interval is read
    #: here rather than given to the decorator: a decorator's arguments
    #: are evaluated when the class is defined, which is before the config
    #: file has been read, so `spacing=CONF...` silently freezes whatever
    #: the default happened to be and an operator's setting never applies.
    _last_report = {}

    #: How many sweeps running each image has been seen unused. In memory
    #: on purpose: a restart delays a removal rather than hastening one.
    _unused_images = {}
    _unused_capsule_images = {}
    _unused_on_full_disk = {}

    def _due(self, name, interval):
        """True at most once per interval, measured from the last yes."""
        now = timeutils.utcnow()
        last = self._last_report.get(name)
        if last is not None and (now - last).total_seconds() < interval:
            return False
        self._last_report[name] = now
        return True

    def __init__(self, container_driver=None):
        super(Manager, self).__init__(CONF)
        self.driver = driver_module.load_container_driver(container_driver)
        self.capsule_driver = driver_module.load_capsule_driver()
        self.host = CONF.host
        self._resource_tracker = None
        self._resource_tracker_lock = threading.Lock()
        self.reportclient = report.SchedulerReportClient()
        self._unclaimed_files = set()
        self._stale_allocations = set()
        self._volumes_released = {}
        self._collecting = False
        self._collecting_lock = threading.Lock()
        self._long_answers = in_parts.Held()
        self._records = records.for_host(self.host)
        #: The capsules being made here after a move, so that being told
        #: again does not queue another try behind the one under way.
        self._moving_in = set()
        self._identity_kept = False
        if self._records is not None:
            container_objects.watch('metering', self._keep_record)

    def _get_driver(self, container):
        if (isinstance(container, objects.Capsule) or
                isinstance(container, objects.CapsuleContainer) or
                isinstance(container, objects.CapsuleInitContainer)):
            return self.capsule_driver
        elif isinstance(container, objects.Container):
            if not isinstance(self.driver, driver_module.ContainerDriver):
                raise exception.ZunException(
                    'This host serves capsules only; the Container API is '
                    'unavailable because container_driver is %(driver)s.'
                    % {'driver': CONF.container_driver})
            return self.driver
        else:
            raise exception.ZunException('Unexpected container type: %(type)s.'
                                         % {'type': type(container)})

    def restore_running_container(self, context, container, current_status):
        if (container.status == consts.RUNNING and
                current_status == consts.STOPPED):
            LOG.debug("Container %(container_uuid)s was recorded in state "
                      "(%(old_status)s) and current state is "
                      "(%(current_status)s), triggering reboot",
                      {'container_uuid': container.uuid,
                       'old_status': container.status,
                       'current_status': current_status})
            self.container_start(context, container)

    def _resume_capsules(self, context):
        """Pick up the capsules this service was starting when it stopped.

        ⚠️ Nothing else would: the thread running them is gone, the sweep
        skips a capsule in Creating, and it would stay that way. A capsule
        with no task state has not reached this service yet: its create may
        still be in the queue.
        """
        try:
            capsules = objects.Capsule.list_by_host(context, self.host)
        except Exception:
            # What it would cost is these capsules, not the service.
            LOG.exception("Could not look for capsules to resume")
            return
        try:
            taken = dbapi.taken_from(context, self.host)
        except Exception:
            # Not known is not "none": one being made elsewhere, picked up
            # here, is undone here, and that takes its addresses with it.
            LOG.exception("Could not read what is being moved from this "
                          "host: no capsule is resumed")
            return
        for capsule in capsules:
            if capsule.uuid in taken:
                LOG.info("Capsule %s is being moved to another host and is "
                         "left to it", capsule.uuid)
                continue
            if capsule.status == consts.REBUILDING:
                move = self._move_to_here(context, capsule.uuid)
                if move is not None:
                    LOG.info("Capsule %s was being made here after a move "
                             "when this service stopped", capsule.uuid)
                    self.capsule_move(context, capsule, move['uuid'])
                    continue
            if self._being_deleted(capsule):
                self._resume_capsule_delete(context, capsule)
                continue
            starting = (capsule.status == consts.CREATING and
                        capsule.task_state == consts.CONTAINER_CREATING)
            if not starting and capsule.status != consts.REBUILDING:
                continue
            try:
                LOG.info("Capsule %s was starting when this service stopped",
                         capsule.uuid)
                on_done = functools.partial(self._capsule_resumed, context,
                                            starting)
                if not self.capsule_driver.resume_capsule(context, capsule,
                                                          on_done):
                    # No sandbox was on record: nothing of it has run, and
                    # making it anew is safe. Said in the words of a sandbox
                    # that did not start, which is what happened and what a
                    # caller tries again for.
                    on_done(capsule, exception.ZunException(
                        reasons.SANDBOX_NOT_STARTED))
            except Exception:
                LOG.exception("Could not resume capsule %s", capsule.uuid)

    def _resume_container_moves(self, context):
        """Go on making the containers moved here when this service stopped."""
        try:
            containers = objects.Container.list_by_host(context, self.host)
        except Exception:
            LOG.exception("Could not look for containers moved here")
            return
        for container in containers:
            if container.status != consts.REBUILDING:
                continue
            move = self._move_to_here(context, container.uuid)
            if move is not None:
                LOG.info("Container %s was being made here after a move "
                         "when this service stopped", container.uuid)
                self.container_move(context, container, move['uuid'])

    def _move_to_here(self, context, uuid):
        """The move that brought a capsule to this host and is not over."""
        try:
            move = dbapi.move_under_way(context, uuid)
        except Exception:
            LOG.exception("Could not read the move of capsule %s", uuid)
            return None
        if (move is not None and move['status'] == 'rebuilding' and
                move['dest_host'] == self.host):
            return move
        return None

    def capsule_move(self, context, capsule, move_uuid):
        """Make here a capsule moved off a host that lost power.

        Told by the API when the move reaches this host, again whenever
        whoever asked for the move asks again, and by this service's own
        start. One try at a time: told while one is under way, nothing.
        """
        uuid = capsule.uuid
        if uuid in self._moving_in:
            return
        self._moving_in.add(uuid)
        utils.spawn_n(self._capsule_move, context, uuid, move_uuid)

    def _capsule_move(self, context, uuid, move_uuid):
        try:
            with lockutils.lock(uuid, lock_file_prefix=consts.NAME_PREFIX):
                self._do_capsule_move(context, uuid, move_uuid)
        except Exception:
            LOG.exception("Could not make capsule %s here after its move",
                          uuid)
        finally:
            self._moving_in.discard(uuid)

    def _do_capsule_move(self, context, uuid, move_uuid):
        move = dbapi.get_move(context, move_uuid)
        if move['status'] != 'rebuilding' or move['dest_host'] != self.host:
            return
        try:
            capsule = objects.Capsule.get_by_uuid(context, uuid)
        except exception.ContainerNotFound:
            return
        if capsule.host != self.host or capsule.status != consts.REBUILDING:
            return
        try:
            self._attach_volumes_of_moved(context, capsule)
            self.capsule_driver.make_moved(context, capsule)
        except exception.CapsuleCreateAbandoned:
            LOG.info("Making capsule %s here stopped: it is given up", uuid)
            return
        except Exception as e:
            # Left as it is, for the next try: whoever asked for the move
            # asks again, and decides when to give it up. Its owner reads
            # why it is not there yet.
            reason = reasons.for_tenant(e, reasons.NOT_REBUILT)
            named = reasons.failed_container_of(e)
            if reason in reasons.will_not_mend():
                capsule.failed_container = named
                # Trying again makes it no better, and whoever asked for
                # the move would wait for nothing. Written off as a move
                # given up is; if that fails, it is found here again.
                LOG.error("Capsule %(uuid)s cannot be made after its move: "
                          "%(reason)s", {'uuid': uuid, 'reason': reason})
                self._write_off_moved(context, capsule, move_uuid, 'error',
                                      reason, only_from=('rebuilding',),
                                      code='move.cannot-be-made')
                return
            LOG.exception("Capsule %s could not be made here yet", uuid)
            if (capsule.status_reason != reason or
                    capsule.failed_container != named):
                capsule.status_reason = reason
                capsule.failed_container = named
                capsule.save(context)
            dbapi.update_move(context, move_uuid, {'detail': reason},
                              only_from=('rebuilding',))
            return
        dbapi.update_move(context, move_uuid,
                          {'status': 'done', 'detail': None},
                          only_from=('rebuilding',))
        LOG.info("Capsule %(uuid)s, moved off %(source)s, runs here",
                 {'uuid': uuid, 'source': move['source_host']})
        notifications.notify(context, capsule, 'evacuate', 'end',
                             host=self.host)

    def container_move(self, context, container, move_uuid):
        """Make and start here a container moved off a host without power.

        As capsule_move: told by the API, again whenever whoever asked
        asks again, and by this service's own start; one try at a time.
        """
        uuid = container.uuid
        if uuid in self._moving_in:
            return
        self._moving_in.add(uuid)
        utils.spawn_n(self._container_move, context, uuid, move_uuid)

    def _container_move(self, context, uuid, move_uuid):
        try:
            with lockutils.lock(uuid, lock_file_prefix=consts.NAME_PREFIX):
                self._do_container_move(context, uuid, move_uuid)
        except Exception:
            LOG.exception("Could not make container %s here after its move",
                          uuid)
        finally:
            self._moving_in.discard(uuid)

    def _do_container_move(self, context, uuid, move_uuid):
        move = dbapi.get_move(context, move_uuid)
        if move['status'] != 'rebuilding' or move['dest_host'] != self.host:
            return
        try:
            container = objects.Container.get_by_uuid(context, uuid)
        except exception.ContainerNotFound:
            return
        if (container.host != self.host or
                container.status != consts.REBUILDING):
            return
        try:
            self._attach_volumes_of_moved(context, container)
            container = self._make_moved_container(context, container)
        except Exception as e:
            # As for a capsule: left for the next try, unless trying
            # again makes it no better.
            reason = reasons.for_tenant(e, reasons.NOT_REBUILT)
            if reason in reasons.will_not_mend():
                LOG.error("Container %(uuid)s cannot be made after its "
                          "move: %(reason)s", {'uuid': uuid, 'reason': reason})
                self._write_off_moved(context, container, move_uuid, 'error',
                                      reason, only_from=('rebuilding',),
                                      code='move.cannot-be-made')
                return
            LOG.exception("Container %s could not be made here yet", uuid)
            if container.status_reason != reason:
                container.status_reason = reason
                container.save(context)
            dbapi.update_move(context, move_uuid, {'detail': reason},
                              only_from=('rebuilding',))
            return
        dbapi.update_move(context, move_uuid,
                          {'status': 'done', 'detail': None},
                          only_from=('rebuilding',))
        LOG.info("Container %(uuid)s, moved off %(source)s, runs here",
                 {'uuid': uuid, 'source': move['source_host']})
        notifications.notify(context, container, 'evacuate', 'end',
                             host=self.host)

    def _make_moved_container(self, context, container):
        """Make a moved container from its record, and start it.

        ⚠️ Not by the path a create or a rebuild takes: those, when they
        fail, end the container as an error and remove the volumes made
        for it, and here every volume holds what its owner wrote. Nothing
        but what an earlier try made here is removed, and a failure is
        raised for the try after it.

        Its ports are the ones it had, so its addresses stay; what it
        wrote outside its volumes is gone with its host.
        """
        self._unmake_moved_container(context, container)
        network_info = self._get_network_info(context, container)
        volumes = {container.uuid: self._get_vol_info(context, container)}
        repo, tag = utils.parse_image_name(
            container.image, container.image_driver,
            registry=container.registry)
        builder = self._get_driver(container)
        if builder.pulls_own_images:
            image = {'driver': container.image_driver, 'path': None,
                     'repo': repo, 'tag': tag}
        else:
            image, loaded = self._pull_image(
                context, container, builder, repo, tag,
                utils.get_image_pull_policy(container.image_pull_policy,
                                            tag))
            if not loaded:
                builder.load_image(image['path'])
        container = self.driver.create(context, container, image,
                                       network_info, volumes)
        container = self.driver.start(context, container)
        container.started_at = timeutils.utcnow()
        container.status_reason = None
        container.task_state = None
        container.save(context)
        return container

    def _unmake_moved_container(self, context, container):
        """Remove what a try at making a moved container left here.

        Its ports are kept: they are the container's, and go when it is
        deleted. On a copy, so that the record does not come to say they
        are kept then too.
        """
        if not self.driver.check_container_exist(container):
            return
        kept = container.obj_clone()
        for addresses in (kept.addresses or {}).values():
            for address in addresses:
                address['preserve_on_delete'] = True
        self.driver.delete(context, kept, True)

    def container_move_abandon(self, context, container, move_uuid):
        """Unmake here a container whose move was given up; write it off."""
        utils.spawn_n(self._container_move_abandon, context, container.uuid,
                      move_uuid)

    def _container_move_abandon(self, context, uuid, move_uuid):
        try:
            with lockutils.lock(uuid, lock_file_prefix=consts.NAME_PREFIX):
                move = dbapi.get_move(context, move_uuid)
                if (move['status'] != 'abandoning' or
                        move['dest_host'] != self.host):
                    return
                try:
                    container = objects.Container.get_by_uuid(context, uuid)
                except exception.ContainerNotFound:
                    container = None
                if container is not None and container.host != self.host:
                    container = None
                self._write_off_moved(context, container, move_uuid,
                                      'abandoned', reasons.NOT_MOVED,
                                      only_from=('abandoning',))
                LOG.info("Container %s, whose move here was given up, is "
                         "written off", uuid)
        except Exception as e:
            # Still being given up: asked again, this is tried again.
            LOG.exception("Could not unmake container %s, whose move was "
                          "given up", uuid)
            try:
                dbapi.update_move(context, move_uuid, {'detail': str(e)[:255]},
                                  only_from=('abandoning',))
            except Exception:
                LOG.exception("Could not say so on move %s", move_uuid)

    def capsule_move_abandon(self, context, capsule, move_uuid):
        """Unmake here a capsule whose move was given up, and write it off.

        A try under way is told to stop first: it holds the capsule's lock
        for as long as an image takes to pull.
        """
        self.capsule_driver.abandon_create(capsule.uuid)
        utils.spawn_n(self._capsule_move_abandon, context, capsule.uuid,
                      move_uuid)

    def _capsule_move_abandon(self, context, uuid, move_uuid):
        try:
            with lockutils.lock(uuid, lock_file_prefix=consts.NAME_PREFIX):
                self._do_capsule_move_abandon(context, uuid, move_uuid)
        except Exception as e:
            # Still being given up: asked again, this is tried again. Not
            # written off before its volumes are known to be let go.
            LOG.exception("Could not unmake capsule %s, whose move was "
                          "given up", uuid)
            try:
                dbapi.update_move(context, move_uuid, {'detail': str(e)[:255]},
                                  only_from=('abandoning',))
            except Exception:
                LOG.exception("Could not say so on move %s", move_uuid)
        finally:
            self.capsule_driver.forget_abandoned(uuid)

    def _do_capsule_move_abandon(self, context, uuid, move_uuid):
        move = dbapi.get_move(context, move_uuid)
        if move['status'] != 'abandoning' or move['dest_host'] != self.host:
            return
        try:
            capsule = objects.Capsule.get_by_uuid(context, uuid)
        except exception.ContainerNotFound:
            capsule = None
        if capsule is not None and capsule.host != self.host:
            capsule = None
        self._write_off_moved(context, capsule, move_uuid, 'abandoned',
                              reasons.NOT_MOVED, only_from=('abandoning',))
        LOG.info("Capsule %s, whose move here was given up, is written off",
                 uuid)

    def _write_off_moved(self, context, capsule, move_uuid, ended_as, reason,
                         only_from, code=None):
        """Unmake a moved capsule here, let go of all it held, end its move.

        In that order, and raising where it stops: one that says Error
        holds no volume and no claim.
        """
        if capsule is not None:
            if isinstance(capsule, objects.Capsule):
                self.capsule_driver.unmake_moved(context, capsule)
            else:
                self._unmake_moved_container(context, capsule)
            self._detach_volumes_of_moved(context, capsule)
            self._release_allocation(context, capsule)
            capsule.status = consts.ERROR
            capsule.task_state = None
            capsule.status_reason = reason
            capsule.save(context)
        values = {'status': ended_as, 'detail': None}
        if code:
            values.update(reason=code, detail=reason)
        dbapi.update_move(context, move_uuid, values, only_from=only_from)

    @staticmethod
    def _holders_of_volumes(moved):
        """Whose records the volumes of a moved capsule or container are on."""
        if not isinstance(moved, objects.Capsule):
            return [moved]
        return (list(moved.init_containers or []) +
                list(moved.containers or []))

    def _detach_volumes_of_moved(self, context, capsule):
        """Let go of what _attach_volumes_of_moved attached; keep the records.

        Raises when a volume could not be let go: the capsule is then not
        written off, since that would say it holds nothing.
        """
        driver = self._get_driver(capsule)
        context = context.elevated()
        members = self._holders_of_volumes(capsule)
        let_go = []
        for member in members:
            for volmap in objects.VolumeMapping.list_by_container(
                    context, member.uuid):
                if at_start.waiting(volmap) or volmap.host != self.host:
                    continue
                if volmap.volume_provider == 'cinder':
                    if not volmap.connection_info:
                        continue
                    if volmap.volume.uuid in [v.volume.uuid for v in let_go]:
                        continue
                driver.detach_volume(context, volmap)
                let_go.append(volmap)
        for volmap in let_go:
            if volmap.volume_provider == 'cinder':
                volmap.connection_info = None
            volmap.host = None
            volmap.save(context)

    def _attach_volumes_of_moved(self, context, capsule):
        """Attach here what a moved capsule mounts, from its records.

        ⚠️ Not by the path a create takes: that one deletes a volume it
        made when the attach fails, and here every volume holds what its
        owner wrote. Nothing is deleted and no record removed: a failure
        is tried again.
        """
        driver = self._get_driver(capsule)
        context = context.elevated()
        members = self._holders_of_volumes(capsule)
        for member in members:
            for volmap in objects.VolumeMapping.list_by_container(
                    context, member.uuid):
                if at_start.waiting(volmap):
                    continue
                if (volmap.volume_provider == 'cinder' and
                        volmap.connection_info and
                        volmap.host == self.host):
                    # By an earlier try, or for another member.
                    continue
                if volmap.host != self.host:
                    volmap.host = self.host
                    volmap.save(context)
                LOG.info('Attaching volume %(volume)s of moved capsule '
                         '%(uuid)s', {'volume': volmap.volume.uuid,
                                      'uuid': capsule.uuid})
                driver.attach_volume(context, volmap, container=capsule)

    def _resume_capsule_delete(self, context, capsule):
        """Finish a delete this service had accepted when it stopped.

        ⚠️ The caller has its 204 and will not ask again. Left alone, the sweep
        finds the sandbox gone and records a stopped capsule, which holds its
        allocation and is billed for it until someone notices.
        """
        try:
            LOG.info("Capsule %s was being deleted when this service stopped",
                     capsule.uuid)
            capsule.task_state = None
            self.container_delete(context, capsule, force=True)
        except Exception:
            LOG.exception("Could not resume the delete of capsule %s",
                          capsule.uuid)

    def _backfill_mac_addresses(self, context):
        """Give the address records made before they had one their MAC.

        Neutron gave the MAC with the port all along; the record kept
        everything else from that answer. One list call for every port on
        this host, and only when some address lacks it, so a host whose
        records are all current asks nothing.
        """
        try:
            records = list(objects.Capsule.list_by_host(context, self.host))
            if isinstance(self.driver, driver_module.ContainerDriver):
                records += objects.Container.list_by_host(context, self.host)
            lacking = [r for r in records
                       if any(a.get('port') and not a.get('mac_addr')
                              for addrs in (r.addresses or {}).values()
                              for a in addrs or [])]
            if not lacking:
                return
            ports = sorted({a['port'] for r in lacking
                            for addrs in r.addresses.values()
                            for a in addrs or [] if a.get('port')})
            api = neutron.NeutronAPI(context.elevated())
            found = {p['id']: p.get('mac_address') for p in api.list_ports(
                id=ports, fields=['id', 'mac_address'])['ports']}
        except Exception as e:                              # noqa: BLE001
            LOG.warning('Could not read the MAC of the ports on this host: '
                        '%s', e)
            return
        for record in lacking:
            addresses = dict(record.addresses)
            changed = False
            for network, addrs in addresses.items():
                for addr in addrs or []:
                    mac = found.get(addr.get('port'))
                    if mac and not addr.get('mac_addr'):
                        addr['mac_addr'] = mac
                        changed = True
            if not changed:
                continue
            # Assigned anew: changing the dict in place would not mark the
            # field changed, and the save would write nothing.
            record.addresses = addresses
            try:
                record.save(context)
            except Exception as e:                          # noqa: BLE001
                LOG.warning('Could not record the MAC of %(uuid)s: %(err)s',
                            {'uuid': record.uuid, 'err': e})

    def _capsule_resumed(self, context, was_starting, capsule, error):
        if error is None:
            if was_starting:
                notifications.notify(context, capsule, 'create', 'end',
                                     host=self.host)
            return
        self._fail_container(
            context, capsule, reasons.for_tenant(error, reasons.NOT_CREATED),
            unset_host=True)

    def know_this_host(self, context, use_runtime=True):
        """Refuse to start on records that are about another machine.

        Called twice: by the command, where only the records can be
        asked (use_runtime False -- no gRPC before the worker is made),
        and by the worker.
        """
        if identity.check(context, self.host) or not use_runtime:
            return
        # Neither a file nor a record: a new machine, which holds nothing
        # of ours -- or a machine whose records are elsewhere, about to
        # have everything it runs taken for what no record puts here.
        # And once the first record is made and written down the two
        # would agree for ever after.
        drivers = [self.driver]
        if self.capsule_driver is not self.driver:
            drivers.append(self.capsule_driver)
        held = set()
        for drv in drivers:
            held.update(drv.owners_held())
        if held:
            raise exception.HostHoldsWhatNoRecordKnows(
                host=self.host, path=CONF.compute.identity_file,
                count=len(held),
                kept='', recorded='')

    def init_containers(self, context):
        try:
            # First, and before the caller listens for requests: what is
            # restored below is what the records put here, and what they
            # do not put here must not be running beside it, nor be
            # started by anything that follows.
            self._reap_what_is_not_held_here(context, at_start=True)
            self._init_containers(context)
        finally:
            # After the records were reconciled with what is here, and
            # whether or not that succeeded: what is heard from now on
            # is acted on either way.
            self._watch_the_runtime()

    def _watch_the_runtime(self):
        if not CONF.docker.watch_events:
            return
        if not isinstance(self.driver, driver_module.ContainerDriver):
            return
        try:
            self._runtime_watch = runtime_watch.RuntimeWatch(
                self.driver, self.host, ended=self._release_after_exit,
                removed=self.release_volumes_of_removed)
            self._runtime_watch.start()
        except Exception as exc:                            # noqa: BLE001
            LOG.warning('Not listening to the runtime: %s', exc)

    def _init_containers(self, context):
        self._backfill_mac_addresses(context)
        self._resume_capsules(context)
        self._resume_container_moves(context)
        if not isinstance(self.driver, driver_module.ContainerDriver):
            # Capsule-only host: no container was ever started through the
            # Container API here, so there is nothing to reconcile.
            return
        containers = objects.Container.list_by_host(context, self.host)
        # TODO(hongbin): init capsules as well
        local_containers, _ = self.driver.list(context)
        uuid_to_status_map = {container.uuid: container.status
                              for container in local_containers}
        starts = (CONF.compute.start_containers_the_daemon_left and
                  getattr(self.driver, 'daemon_starts_containers', False))
        left = []
        for container in containers:
            current_status = uuid_to_status_map[container.uuid]
            # As the records had it when the host went down: what follows
            # may write over it what the runtime says now.
            recorded_status = container.status
            # Volumes first: an operation _init_container resumes runs in
            # a thread of its own, on this same object, and a start must
            # find them mounted. Not for a container on its way out,
            # whose delete would be detaching them meanwhile.
            if (CONF.compute.remount_container_volume and
                    not self._being_deleted(container)):
                self._remount_volume(context, container)
            resumed = self._init_container(context, container)
            # The resumed operation decides the state it ends in; a
            # restore beside it would race it for the same container.
            if resumed:
                continue
            if starts and self._daemon_would_have_started(
                    container, recorded_status, current_status):
                # The daemon was told to start nothing (--restart=false),
                # so that what is no longer this host's was removed, above,
                # before anything ran. What is this host's is started now.
                left.append(container)
            elif CONF.compute.resume_container_state:
                self.restore_running_container(context,
                                               container,
                                               current_status)
        self._start_what_the_daemon_left(context, left)

    #: Seconds before each further try at starting a container the daemon
    #: left; the last is repeated.
    _STARTED_AGAIN_AFTER = (5, 10, 20, 30)

    def _start_what_the_daemon_left(self, context, containers):
        if containers:
            utils.spawn_n(self._start_until_they_run, context, containers)

    def _start_until_they_run(self, context, containers):
        """Start these, and again those that would not start.

        ⚠️ A host that is back is not all back at once. This service has
        been up a minute and a half before the host's network agent was:
        the port of a container could then not be bound, its start
        failed, and tried once it stayed stopped until somebody started
        it by hand -- one whose owner had asked for `always`. What it
        waits for is not asked: whatever a start needs, a start that
        works says it is there.

        For [compute]start_containers_the_daemon_left_within seconds
        from now, after which what has not started is left as its last
        try left it, and said so.
        """
        deadline = (time.monotonic() +
                    CONF.compute.start_containers_the_daemon_left_within)
        tries = 0
        while True:
            containers = self._start_each_once(context, containers,
                                               again=tries > 0)
            if not containers:
                return
            wait = self._STARTED_AGAIN_AFTER[
                min(tries, len(self._STARTED_AGAIN_AFTER) - 1)]
            tries += 1
            if time.monotonic() + wait > deadline:
                break
            time.sleep(wait)
        for container in containers:
            LOG.error('Container %(uuid)s has not started in the %(for)s '
                      'seconds since this service did, after the host was '
                      'down; it is left as it is',
                      {'uuid': container.uuid,
                       'for': CONF.compute.
                       start_containers_the_daemon_left_within})

    def _start_each_once(self, context, containers, again=False):
        """Try each, all at the same time. Those that are to be tried again."""
        left = []
        done = threading.Semaphore(0)

        def one(container):
            try:
                if not self._started_or_not_ours_to_start(
                        context, container, again):
                    left.append(container)
            except Exception:
                # Not known what became of it: not tried again blindly.
                LOG.exception('Could not start container %s again',
                              container.uuid)
            finally:
                done.release()

        for container in containers:
            utils.spawn_n(one, container)
        for _container in containers:
            done.acquire()
        return [container for container in containers if container in left]

    def _started_or_not_ours_to_start(self, context, container, again):
        """False for one that did not start and is still to be started.

        ⚠️ What the record says of it counts only on a further try. On
        the first it still says Running, of a container the caller has
        just seen stopped: the host went down under it and nothing was
        there to write that. Taken at its word, none was ever started.
        """
        @utils.synchronized(container.uuid)
        def start():
            if not self._caught_up(container):
                return True
            if (container.host != self.host or container.task_state or
                    self._being_deleted(container)):
                # Moved, or in its owner's hands.
                return True
            if again and container.status not in (consts.STOPPED,
                                                  consts.ERROR):
                # Error is how the try before this one left it, Stopped
                # what the runtime was then found to say. Anything else
                # somebody else has written since.
                return True
            # A copy for each try: an action is found again by the request
            # it was recorded under, and belongs to the container's owner,
            # who reads it. Without one the start had no action to finish,
            # and that was what was logged instead of why it had failed.
            own = context.elevated()
            own.project_id = container.project_id
            own.request_id = 'req-' + uuidutils.generate_uuid()
            # When this try began: an action's start is read from here.
            own.timestamp = timeutils.utcnow()
            objects.ContainerAction.action_start(
                own, container.uuid, container_actions.START,
                want_result=False)
            LOG.info('Starting container %s, as its restart policy has it '
                     'after the host was down', container.uuid)
            try:
                with utils.FinishAction(own, container_actions.START,
                                        container.uuid):
                    self._do_container_start(own, container,
                                             to_be_tried_again=True)
            except Exception as exc:
                LOG.warning('Container %(uuid)s did not start and is tried '
                            'again: %(why)s',
                            {'uuid': container.uuid, 'why': exc})
                return False
            return True

        return start()

    @staticmethod
    def _daemon_would_have_started(container, recorded_status,
                                   current_status):
        """Whether dockerd, starting, would have started this container.

        `always` whatever it was before. `unless-stopped` and `on-failure`
        if it was running when the host went down: the first was then not
        stopped by its owner, and for the second a host going down under
        it is a failure, as the exit code dockerd finds (255) says too.
        Without a policy dockerd leaves it stopped, and so is it here.
        """
        if current_status != consts.STOPPED:
            # Running already, or never made, or unknown to the runtime.
            return False
        if (container.task_state or
                recorded_status not in (consts.RUNNING, consts.STOPPED)):
            return False
        name = (container.restart_policy or {}).get('Name') or 'no'
        if name == 'always':
            return True
        if name in ('unless-stopped', 'on-failure'):
            return recorded_status == consts.RUNNING
        return False

    @staticmethod
    def _being_deleted(container):
        return (container.status == consts.DELETING or
                container.task_state == consts.CONTAINER_DELETING)

    def _init_container(self, context, container):
        """Initialize this container during zun-compute init.

        Returns True when an interrupted operation was resumed (in the
        background), False when there was nothing to resume.
        """

        if (container.status == consts.CREATING or
            container.task_state in [consts.CONTAINER_CREATING,
                                     consts.IMAGE_PULLING,
                                     consts.NETWORK_ATTACHING,
                                     consts.NETWORK_DETACHING,
                                     consts.SG_ADDING,
                                     consts.SG_REMOVING]):
            LOG.debug("Container %s failed to create correctly, "
                      "setting to ERROR state", container.uuid)
            container.task_state = None
            container.status = consts.ERROR
            container.status_reason = _("Container failed to create correctly")
            container.save()
            return False

        if self._being_deleted(container):
            LOG.debug("Container %s in transitional state %s at start-up "
                      "retrying delete request",
                      container.uuid, container.task_state)
            self._clear_interrupted(context, container)
            self.container_delete(context, container, force=True)
            return True

        if container.task_state == consts.CONTAINER_REBOOTING:
            LOG.debug("Container %s in transitional state %s at start-up "
                      "retrying reboot request",
                      container.uuid, container.task_state)
            self._clear_interrupted(context, container)
            self.container_reboot(context, container,
                                  CONF.docker.default_timeout)
            return True

        if container.task_state == consts.CONTAINER_STOPPING:
            LOG.debug("Container %s in transitional state %s at start-up "
                      "retrying stop request",
                      container.uuid, container.task_state)
            self._clear_interrupted(context, container)
            self.container_stop(context, container,
                                CONF.docker.default_timeout)
            return True

        if container.task_state == consts.CONTAINER_STARTING:
            LOG.debug("Container %s in transitional state %s at start-up "
                      "retrying start request",
                      container.uuid, container.task_state)
            self._clear_interrupted(context, container)
            self.container_start(context, container)
            return True

        if container.task_state == consts.CONTAINER_PAUSING:
            self._clear_interrupted(context, container)
            self.container_pause(context, container)
            return True

        if container.task_state == consts.CONTAINER_UNPAUSING:
            self._clear_interrupted(context, container)
            self.container_unpause(context, container)
            return True

        if container.task_state == consts.CONTAINER_KILLING:
            self._clear_interrupted(context, container)
            self.container_kill(context, container)
            return True
        return False

    @staticmethod
    def _clear_interrupted(context, container):
        """Clear the task state of an operation zun-compute did not finish.

        The operation resumed in its place re-reads the record once it
        holds the container's lock (_caught_up), and would read this one
        back: finding a task state set, it would neither set its own nor
        clear it, nor save what it did -- a stop resumed after a restart
        ended the container and left the record Running and stopping.
        """
        container.task_state = None
        container.save(context)

    def _remount_volume(self, context, container):
        driver = self._get_driver(container)
        volmaps = objects.VolumeMapping.list_by_container(context,
                                                          container.uuid)
        for volmap in volmaps:
            if at_start.waiting(volmap):
                continue
            LOG.info('Re-attaching volume %(volume_id)s to %(host)s',
                     {'volume_id': volmap.cinder_volume_id,
                      'host': CONF.host})
            try:
                driver.attach_volume(context, volmap, container=container)
            except Exception as e:
                LOG.exception("Failed to re-attach volume %(volume_id)s to "
                              "container %(container_id)s: %(error)s",
                              {'volume_id': volmap.cinder_volume_id,
                               'container_id': volmap.container_uuid,
                               'error': str(e)})
                msg = _("Internal error on recovering container volume")
                self._fail_container(context, container, msg, unset_host=False)

    def _fail_container(self, context, container, error, unset_host=False,
                        keeps_volumes=False):
        """Write a container down as failed.

        keeps_volumes: it is one that was there before what failed, and is
        there after it -- a start that failed. Its volumes stay its own,
        attached and on record, as docker keeps a container's volumes
        until the container is removed: letting them go here took what
        the container had written to a volume made for it, and left it
        with no volume at all the next time it started. Not kept by one
        that goes with its failure (auto-remove): nothing comes after
        that would let them go.
        """
        if not keeps_volumes or container.auto_remove:
            try:
                self._detach_volumes(context, container)
            except Exception as e:
                LOG.exception("Failed to detach volumes: %s", str(e))

        if unset_host:
            self._release_allocation(context, container)

        if container.auto_remove:
            # docker removes an auto-remove container that failed to
            # start, and the tenant has already read the error from the
            # call that failed. Left as ERROR instead, every failed
            # `docker run --rm` leaves a record behind: enough of them
            # exhaust the project's quota, and the tenant is then told
            # about the quota -- two steps away from what actually went
            # wrong. Marked DELETED, the record is collected by
            # delete_unused_containers, which looks for this host's
            # rows -- so the host is kept even when the caller asked
            # for it to be unset.
            LOG.info('Marking failed auto-remove container %(uuid)s '
                     'DELETED: %(error)s',
                     {'uuid': container.uuid, 'error': error})
            container.status = consts.DELETED
            container.status_reason = error
            container.save(context)
            self._collect_removed_soon()
            return

        container.status = consts.ERROR
        container.status_reason = error
        if unset_host:
            container.host = None
        container.save(context)
        if keeps_volumes:
            self._release_volumes_of_stopped(context, container,
                                             not_started=True)
        if isinstance(container, objects.Capsule):
            self._fail_unfinished_members(context, container, error,
                                          lost_sandbox=unset_host)

    @staticmethod
    def _fail_unfinished_members(context, capsule, error, lost_sandbox=False):
        """Nothing is left to finish a member the capsule was starting.

        ⚠️ A capsule that lost its host lost its sandbox too, with the members
        that had already started in it: the driver removes what it made on its
        way out. Nothing reads a member of a hostless capsule again, so one
        left at Running would say so until the capsule is deleted, with no
        allocation behind it.
        """
        unfinished = {consts.CREATING}
        if lost_sandbox:
            unfinished.add(consts.RUNNING)
        for member in itertools.chain(capsule.init_containers or [],
                                      capsule.containers or []):
            if member.status in unfinished:
                member.status = consts.ERROR
                member.status_reason = error
                member.save(context)

    def _release_allocation(self, context, container):
        """Give back the claim of a record that has lost its host.

        Waiting for volumes, attaching them and the disk check all run before
        the claim's own error handling, so nothing else releases theirs. The
        periodic sweep would, later, and not at all on a host shared with
        nova, where the allocation then stays until an operator removes it.
        """
        if isinstance(container, (objects.CapsuleContainer,
                                  objects.CapsuleInitContainer)):
            # Placement knows the capsule, not its members.
            return
        try:
            self.reportclient.delete_allocation_for_container(
                context, container.uuid)
        except Exception:
            # Never let cleanup mask the failure being recorded.
            LOG.exception("Could not release the placement allocation of %s",
                          container.uuid)

    @staticmethod
    def _reason_for(error):
        """What a tenant reads about a volume that failed a create.

        ⚠️ kubezun retries on the fallback (pkg/zun/status.go, VolumeFailed).
        """
        return (str(error) if isinstance(error, exception.VolumeNotPrepared)
                else exception.VolumeNotPrepared.message)

    def _wait_for_volumes_available(
            self, context, requested_volumes, container,
            timeout=CONF.volume.timeout_wait_volume_available,
            poll_interval=1):
        driver = self._get_driver(container)
        start_time = time.time()
        msg = _("Volumes did not reach available status after "
                "%d seconds") % (timeout)
        try:
            volmaps = (v for v in itertools.chain.from_iterable(
                requested_volumes.values()) if not at_start.waiting(v))
            volmap = next(volmaps)
            while time.time() - start_time < timeout:
                is_available, is_error = driver.is_volume_available(
                    context, volmap)
                if is_available:
                    volmap = next(volmaps)
                if is_error:
                    break
                time.sleep(poll_interval)
        except StopIteration:
            return
        except Exception as e:
            # This runs in a background task nobody watches. Left to end it,
            # the record stays in Creating for good, with no reason given.
            LOG.exception("Could not read the volumes of container %s",
                          container.uuid)
            msg = self._reason_for(e)
        volmaps = itertools.chain.from_iterable(requested_volumes.values())
        for volmap in volmaps:
            if volmap.auto_remove:
                try:
                    driver.delete_volume(context, volmap)
                except Exception:
                    LOG.exception("Failed to delete volume")
        self._fail_container(context, container, msg, unset_host=True)
        raise exception.Conflict(msg)

    def _wait_for_volumes_deleted(
            self, context, volmaps, container,
            timeout=CONF.volume.timeout_wait_volume_deleted,
            poll_interval=1):
        start_time = time.time()
        try:
            volmaps = itertools.chain(volmaps)
            volmap = next(volmaps)
            while time.time() - start_time < timeout:
                if not volmap.auto_remove:
                    volmap = next(volmaps)
                driver = self._get_driver(container)
                is_deleted, is_error = driver.is_volume_deleted(
                    context, volmap)
                if is_deleted:
                    volmap = next(volmaps)
                if is_error:
                    break
                time.sleep(poll_interval)
        except StopIteration:
            return
        msg = _("Volumes cannot be successfully deleted after "
                "%d seconds") % (timeout)
        self._fail_container(context, container, msg, unset_host=True)
        raise exception.Conflict(msg)

    def _check_support_disk_quota(self, context, container):
        if isinstance(container, objects.Capsule):
            self._check_members_disk_quota(context, container)
            return
        driver = self._get_driver(container)
        base_device_size = driver.get_host_default_base_size()
        if base_device_size:
            # NOTE(kiennt): If default_base_size is not None, it means
            #               host storage_driver is in list ['devicemapper',
            #               windowfilter', 'zfs', 'btrfs']. The following
            #               block is to prevent Zun raises Exception every time
            #               if user do not set container's disk and
            #               default_disk less than base_device_size.
            # FIXME(kiennt): This block is too complicated. We should find
            #                new efficient way to do the check.
            if not container.disk:
                container.disk = math.ceil(max(base_device_size,
                                               CONF.default_disk))
                return
            else:
                if container.disk < base_device_size:
                    msg = _('Disk size cannot be smaller than '
                            '%(base_device_size)s.') % {
                                'base_device_size': base_device_size
                    }
                    self._fail_container(context, container,
                                         msg, unset_host=True)
                    raise exception.Invalid(msg)
        unenforceable = driver.unenforceable_limits(container)
        if unenforceable:
            # Said here rather than in the driver so the caller is still
            # listening: past this point the create is a cast and a refusal
            # only reaches a log.
            msg = _('This host cannot apply %(options)s, so the container '
                    'was not created rather than started without '
                    '%(them)s.') % {
                'options': ', '.join(option for _field, option
                                     in unenforceable),
                'them': 'it' if len(unenforceable) == 1 else 'them'}
            self._fail_container(context, container, msg, unset_host=True)
            raise exception.Invalid(msg)
        shm = getattr(container, 'shm_size', None)
        try:
            memory = float(container.memory or 0)
        except (TypeError, ValueError):
            memory = 0
        if (isinstance(shm, int) and not isinstance(shm, bool)
                and memory and shm > memory):
            # What is written to /dev/shm is counted as the container's
            # memory (measured, under a VM runtime as on the host), so a
            # size above the limit is one that can never be filled: the
            # container is killed on the way there. Both are in MiB.
            msg = _('--shm-size (%(shm)dM) cannot be more than the memory '
                    'limit (%(memory)dM): what is written to /dev/shm '
                    'counts as the container\'s memory.') % {
                'shm': shm, 'memory': memory}
            self._fail_container(context, container, msg, unset_host=True)
            raise exception.Invalid(msg)
        # NOTE(kiennt): Only raise Exception when user passes disk size and
        #               the disk quota feature isn't supported in host.
        if not driver.node_support_disk_quota(container):
            if container.disk:
                msg = _('Your host does not support disk quota feature.')
                self._fail_container(context, container, msg, unset_host=True)
                raise exception.Invalid(msg)
            LOG.warning("Ignore the configured default disk size because "
                        "the driver does not support disk quota.")
        if (driver.node_support_disk_quota(container) and
                not container.disk):
            container.disk = CONF.default_disk
            return

    def _check_members_disk_quota(self, context, capsule):
        """As for a container, for each container in the capsule.

        The capsule has no filesystem of its own: its disk is the sum of
        theirs, or the more the API has had placed for its scratch volumes.
        """
        members = (list(capsule.init_containers or []) +
                   list(capsule.containers or []))
        if not self._get_driver(capsule).node_support_disk_quota(capsule):
            if any(member.disk for member in members):
                msg = _('Your host does not support disk quota feature.')
                self._fail_container(context, capsule, msg, unset_host=True)
                raise exception.Invalid(msg)
            return
        for member in members:
            if not member.disk:
                member.disk = CONF.default_disk
                member.save(context)
        capsule.disk = max(capsule.disk or 0,
                           sum(member.disk or 0 for member in members))

    def container_create(self, context, limits, requested_networks,
                         requested_volumes, container, run, pci_requests=None):
        @utils.synchronized(container.uuid)
        def do_container_create():
            try:
                with utils.FinishAction(context, container_actions.CREATE,
                                        container.uuid):
                    self._wait_for_volumes_available(
                        context, requested_volumes, container)
                    self._attach_volumes(context, container,
                                         requested_volumes)
                    self._check_support_disk_quota(context, container)
                    created_container = self._do_container_create(
                        context, container, requested_networks,
                        requested_volumes, pci_requests, limits)
                    if run:
                        self._do_container_start(context, created_container)
            except exception.ImagePullRefused:
                # An answer, on the container and its action by now, and
                # not something the task failed at (_say_not_created).
                pass
            except Exception as e:
                if not (isinstance(e, exception.CapsuleCreateAbandoned) or
                        (isinstance(e, self._ENDS_OF_ONE_DELETED) and
                         self._fresh_record(container) is None)):
                    raise
                # What the tenant asked for, and not this node failing:
                # the create ends on whatever it next wrote to a record
                # that is gone, and each such end was logged with its
                # stack as an unhandled error. What it had attached was
                # given back where it failed.
                LOG.info('%(uuid)s was deleted while it was being created '
                         '(%(how)s); its create ends here',
                         {'uuid': container.uuid, 'how': type(e).__name__})

        # A create waits for the init containers to finish, which the tenant
        # decides. Not on the pool, or those waits are all the pool does.
        if (isinstance(container, objects.Capsule) and
                container.init_containers):
            utils.spawn_worker(do_container_create)
        else:
            utils.spawn_n(do_container_create)

    #: What a create ends on when its record has gone from under it:
    #: the record or its action not found, or a row written against it
    #: refused.
    _ENDS_OF_ONE_DELETED = (exception.ContainerNotFound,
                            exception.ContainerActionNotFound,
                            db_exc.DBReferenceError)

    @staticmethod
    def _say_not_created(message, error):
        """Log why a container was not created, or not started.

        With its stack, unless it is a pull that was refused: that is an
        answer written for the tenant, and reads in a node's log as the
        node failing, three times over for every time a tenant is told.
        """
        if isinstance(error, (exception.ImagePullRefused,
                              exception.CapsuleCreateAbandoned)):
            # The second: deleted while it was being made, by the tenant.
            LOG.info(message, str(error))
        elif reasons.of_the_asking(error):
            # What was asked for and cannot be had -- a user or a command
            # the image has not -- on this node or any other.
            LOG.info(message, str(error))
        else:
            LOG.exception(message, str(error))

    @contextlib.contextmanager
    def _update_task_state(self, context, container, task_state):
        if container.task_state is not None:
            LOG.debug('Skip updating container task state to %(task_state)s '
                      'because its current task state is: '
                      '%(current_task_state)s',
                      {'task_state': task_state,
                       'current_task_state': container.task_state})
            yield
            return

        container.task_state = task_state
        container.save(context)
        try:
            yield
        finally:
            container.task_state = None
            container.save(context)

    @staticmethod
    def _pull_image(context, container, builder, repo, tag, policy):
        """Have a driver pull a container's image, from the cache if any."""
        driver_name = container.image_driver
        # The image of a capsule itself is the operator's.
        operators = isinstance(container, objects.Capsule)
        images = None if operators else image_cache.for_container(container)
        name = utils.image_reference(repo, tag)
        if images is None or driver_name != 'docker' or operators:
            # With Never nothing is pulled.
            with (contextlib.nullcontext() if operators or policy == 'never'
                  else image_guard.pulling(builder, container.project_id,
                                           name)):
                image, loaded = builder.pull_image(
                    context, repo, tag, policy, driver_name,
                    registry=container.registry)
            image['repo'], image['tag'] = repo, tag
            return image, loaded
        with images.locate(container,
                           image_cache.registry_of(container, name),
                           name=name) as found, image_guard.pulling(
                               builder, container.project_id, found.ref,
                               found.size,
                               room=image_guard.room(container)) as packed:
            cached, _at, digest = found.ref.partition('@')
            registry = objects.Registry(
                context, domain=found.host, username=found.username,
                password=found.password)
            try:
                # ⚠️ Always: that the node has it can be another tenant's
                # doing. The layers it has are not fetched again.
                image, loaded = builder.pull_image(
                    context, cached, digest, 'always', driver_name,
                    registry=registry)
            except exception.ImageNotFound:
                raise exception.ImageNotFound(image=name)
            except exception.ZunException as e:
                raise exception.ZunException(
                    str(e).replace(found.ref, name).replace(
                        cached, repo)) from e
        image['repo'], image['tag'] = cached, digest
        # For the driver, which sizes what the container may write by it.
        image['packed_size'] = packed
        return image, loaded

    def _do_container_create_base(self, context, container, requested_networks,
                                  requested_volumes,
                                  limits=None):
        with self._update_task_state(context, container,
                                     consts.CONTAINER_CREATING):
            image_driver_name = container.image_driver
            try:
                repo, tag = utils.parse_image_name(
                    container.image, image_driver_name,
                    registry=container.registry)
            except exception.InvalidReference:
                with excutils.save_and_reraise_exception():
                    self._fail_container(context, container,
                                         reasons.IMAGE_NAME_INVALID)
            image_pull_policy = utils.get_image_pull_policy(
                container.image_pull_policy, tag)
            # By the object's own driver: on a host serving both, a capsule
            # and a container can be built by different drivers with different
            # answers to this.
            builder = self._get_driver(container)
            if not builder.pulls_own_images:
                try:
                    # TODO(hongbin): move image pulling logic to docker driver
                    image, image_loaded = self._pull_image(
                        context, container, builder, repo, tag,
                        image_pull_policy)
                    tag = image['tag']
                    if not image_loaded:
                        builder.load_image(image['path'])
                except exception.ImageNotFound as e:
                    with excutils.save_and_reraise_exception():
                        LOG.error(str(e))
                        self._fail_container(
                            context, container,
                            reasons.for_tenant(e, reasons.IMAGE_NOT_PULLED))
                except exception.DockerError as e:
                    with excutils.save_and_reraise_exception():
                        LOG.error("Error occurred while calling Docker image "
                                  "API: %s", str(e))
                        self._fail_container(
                            context, container,
                            reasons.for_tenant(e, reasons.IMAGE_NOT_PULLED))
                except Exception as e:
                    with excutils.save_and_reraise_exception():
                        self._say_not_created("Unexpected exception: %s", e)
                        self._fail_container(
                            context, container,
                            reasons.for_tenant(e, reasons.IMAGE_NOT_PULLED))
            else:
                # This driver pulls images itself while creating the container
                # (the CRI driver does so per container), so there is nothing
                # to pre-pull here and no local image path to hand over.
                image = {'driver': image_driver_name, 'path': None,
                         'repo': repo, 'tag': tag}

            container.image_driver = image.get('driver')
            container.save(context)
            try:
                if image['driver'] == 'glance' and image.get('path'):
                    self.driver.read_tar_image(image)
                if image['tag'] != tag:
                    LOG.warning("The input tag is different from the tag in "
                                "tar")
                if isinstance(container, objects.Capsule):
                    container = self.capsule_driver.create_capsule(
                        context, container, image, requested_networks,
                        requested_volumes)
                    # A capsule is started by being created and never goes
                    # through start(), which is what stamps a container; left
                    # unset, its payloads and readings said it never started
                    # and its lifetime could not be worked out.
                    if container.status == consts.RUNNING:
                        container.started_at = timeutils.utcnow()
                elif isinstance(container, objects.Container):
                    try:
                        # Copies: the driver takes from what it is given as
                        # it goes, and may be asked a second time below.
                        container = self.driver.create(
                            context, container, image,
                            copy.copy(requested_networks),
                            copy.copy(requested_volumes))
                    except exception.DockerError as e:
                        if (builder.pulls_own_images or
                                not self._image_is_gone(e)):
                            raise
                        # ⚠️ Between its pull and this, the image is on the
                        # node with no container to its name, and whatever
                        # collects unused images there may take it. Once:
                        # a second time is not that.
                        LOG.warning('The image of container %(uuid)s was '
                                    'gone from the node by the time it was '
                                    'to be created; pulling it again: '
                                    '%(err)s',
                                    {'uuid': container.uuid, 'err': e})
                        image, _loaded = self._pull_image(
                            context, container, builder, repo, tag,
                            image_pull_policy)
                        container = self.driver.create(
                            context, container, image, requested_networks,
                            requested_volumes)
                return container
            except exception.DockerError as e:
                with excutils.save_and_reraise_exception():
                    LOG.error("Error occurred while calling Docker create "
                              "API: %s", str(e))
                    self._fail_container(
                        context, container,
                        reasons.for_tenant(e, reasons.NOT_CREATED),
                        unset_host=True)
            except Exception as e:
                with excutils.save_and_reraise_exception():
                    self._say_not_created("Unexpected exception: %s", e)
                    self._fail_container(
                        context, container,
                        reasons.for_tenant(e, reasons.NOT_CREATED),
                        unset_host=True)

    @staticmethod
    def _image_is_gone(error):
        """Whether the runtime refused a create for want of the image."""
        return 'no such image' in str(error).lower()

    @wrap_container_event(prefix='compute')
    def _do_container_create(self, context, container, requested_networks,
                             requested_volumes, pci_requests=None,
                             limits=None):
        LOG.debug('Creating container: %s', container.uuid)
        notifications.notify(context, container, 'create', 'start',
                             host=self.host)

        try:
            rt = self._get_resource_tracker()
            with rt.container_claim(context, container, pci_requests, limits):
                created_container = self._do_container_create_base(
                    context, container, requested_networks, requested_volumes,
                    limits)
                notifications.notify(context, created_container, 'create',
                                     'end', host=self.host)
                return created_container
        except exception.ResourcesUnavailable as e:
            with excutils.save_and_reraise_exception():
                LOG.exception("Container resource claim failed: %s",
                              str(e))
                notifications.notify_error(context, container, 'create', e,
                                           host=self.host)
                self._fail_container(
                    context, container,
                    reasons.for_tenant(e, reasons.NOT_CREATED),
                    unset_host=True)
        except Exception as e:
            # ⚠️ Every OTHER failure has to give the claim back too, and this
            # branch did not exist. The claim is written to placement before
            # the container is built; the context manager's abort() only rolls
            # back this service's in-memory usage, so an image that would not
            # pull, a runtime that refused, a port that would not bind -- any
            # of them left placement believing the resources were still held.
            # Nothing ever collects those: they are keyed by a container uuid
            # that no longer exists, so they accumulate for the life of the
            # deployment until the node looks full and schedules nothing.
            #
            # Measured on the lab after a day of a controller recreating pods
            # in a loop: 241 allocations against two nodes whose live capsule
            # count was 22 and 0. Deleting is safe on any path -- placement
            # returns 404 for an allocation that is already gone, and the
            # reportclient treats that as success.
            with excutils.save_and_reraise_exception():
                self._say_not_created("Container create failed, releasing "
                                      "its placement allocation: %s", e)
                notifications.notify_error(context, container, 'create', e,
                                           host=self.host)
                try:
                    self.reportclient.delete_allocation_for_container(
                        context, container.uuid)
                except Exception:
                    # Never let cleanup mask the real failure above.
                    LOG.exception("Could not release the placement allocation "
                                  "for %s; it will need reclaiming",
                                  container.uuid)

    def _attach_volumes_for_capsule(self, context, capsule, requested_volumes):
        try:
            for c in (capsule.init_containers or []):
                self._attach_volumes(context, c, requested_volumes,
                                     capsule=capsule)
            for c in (capsule.containers or []):
                self._attach_volumes(context, c, requested_volumes,
                                     capsule=capsule)
        except Exception as e:
            # The member has been marked, but the capsule is what a tenant
            # reads and what the create waits on: left alone it stays in
            # Creating for good.
            with excutils.save_and_reraise_exception():
                self._fail_container(context, capsule, self._reason_for(e),
                                     unset_host=True)

    def _attach_volumes(self, context, container, requested_volumes,
                        capsule=None):
        if isinstance(container, objects.Capsule):
            self._attach_volumes_for_capsule(context, container,
                                             requested_volumes)
            return

        reached = []
        try:
            volmaps = requested_volumes.get(container.uuid, [])
            for volmap in volmaps:
                volmap.container_uuid = container.uuid
                volmap.host = self.host
                volmap.create(context)
                reached.append(volmap)
                if at_start.waiting(volmap):
                    continue
                if (volmap.connection_info and
                        (isinstance(container, objects.CapsuleContainer) or
                         isinstance(container, objects.CapsuleInitContainer))):
                    # NOTE(hongbin): In this case, the volume is already
                    # attached to this host so we don't need to do it again.
                    # This will happen only if there are multiple containers
                    # inside a capsule sharing the same volume.
                    continue
                self._attach_volume(context, container, volmap,
                                    capsule=capsule)
                self._refresh_attached_volumes(requested_volumes, volmap)
        except Exception as e:
            with excutils.save_and_reraise_exception():
                self._delete_unreached_volumes(context, container,
                                               requested_volumes, reached)
                self._fail_container(context, container, self._reason_for(e),
                                     unset_host=True)

    def _delete_unreached_volumes(self, context, container,
                                  requested_volumes, reached):
        """Delete the volumes Zun made for mounts it never got to.

        The mounts are attached in turn and the first failure ends the
        loop, so a mount after it has no mapping yet. The detach that
        follows finds volumes by their mappings and never sees it: a
        volume made from a size for such a mount was left in Cinder,
        available and counted against the project, after the container
        was deleted. A capsule hands every member's mounts in, so the
        members after the one that failed are covered as well.
        """
        reached_ids = {id(v) for v in reached}
        handled = {v.cinder_volume_id for v in reached}
        driver = self._get_driver(container)
        context = context.elevated()
        for volmap in itertools.chain.from_iterable(
                requested_volumes.values()):
            volume_id = volmap.cinder_volume_id
            if (id(volmap) in reached_ids or not volmap.auto_remove or
                    not volume_id or volume_id in handled):
                continue
            handled.add(volume_id)
            # A member before the one that failed may hold it; the detach
            # takes it away with the last of its mappings.
            if objects.VolumeMapping.list_by_cinder_volume(context,
                                                           volume_id):
                continue
            try:
                driver.delete_volume(context, volmap)
            except Exception:
                LOG.exception("Failed to delete volume %s, made for a "
                              "mount the create did not reach.", volume_id)

    def _attach_volume(self, context, container, volmap, capsule=None):
        driver = self._get_driver(container)
        context = context.elevated()
        LOG.info('Attaching volume %(volume_id)s to %(host)s',
                 {'volume_id': volmap.cinder_volume_id,
                  'host': CONF.host})
        try:
            # The runtime, which decides how a volume is handed over, is the
            # capsule's: a member's record may not name one.
            driver.attach_volume(context, volmap,
                                 container=capsule or container)
        except Exception:
            with excutils.save_and_reraise_exception():
                LOG.error("Failed to attach volume %(volume_id)s to "
                          "container %(container_id)s",
                          {'volume_id': volmap.cinder_volume_id,
                           'container_id': volmap.container_uuid})
                if volmap.auto_remove:
                    try:
                        driver.delete_volume(context, volmap)
                    except Exception:
                        LOG.exception("Failed to delete volume %s.",
                                      volmap.cinder_volume_id)
                volmap.destroy()

    def _refresh_attached_volumes(self, requested_volumes, attached_volmap):
        volmaps = itertools.chain.from_iterable(requested_volumes.values())
        for volmap in volmaps:
            if volmap.volume_id != attached_volmap.volume_id:
                continue
            if (volmap.obj_attr_is_set('uuid') and
                    volmap.uuid == attached_volmap.uuid):
                continue
            volmap.volume.refresh()

    def _detach_volumes_for_capsule(self, context, capsule, reraise):
        for c in (capsule.init_containers or []):
            self._detach_volumes(context, c, reraise)
        for c in (capsule.containers or []):
            self._detach_volumes(context, c, reraise)

    def _detach_volumes(self, context, container, reraise=True):
        if isinstance(container, objects.Capsule):
            self._detach_volumes_for_capsule(context, container, reraise)
            return

        volmaps = objects.VolumeMapping.list_by_container(context,
                                                          container.uuid)
        auto_remove_volmaps = []
        for volmap in volmaps:
            # Asked before the detach, which takes this mapping away. Only a
            # Cinder volume outlives its mappings: anything else is gone with
            # the detach, and has no id to count by -- a NULL matches every
            # such mapping in the project, so the last of them was removed a
            # second time, and the delete failed on what was already gone.
            last_of_cinder_volume = (
                volmap.cinder_volume_id and
                len(objects.VolumeMapping.list_by_cinder_volume(
                    context, volmap.cinder_volume_id)) == 1)
            kept = self._detach_volume(context, container, volmap,
                                       reraise=reraise) is False
            if kept:
                # Still connected: not one to delete yet. The sweep that
                # lets it go deletes it.
                continue
            if volmap.auto_remove and last_of_cinder_volume:
                self._get_driver(container).delete_volume(context, volmap)
                auto_remove_volmaps.append(volmap)
        self._wait_for_volumes_deleted(context, auto_remove_volmaps, container)

    def _attach_volumes_at_start(self, context, container):
        """Attach what was left for the start, and wait for it if need be.

        One that cannot be had leaves the container as it was: it has not
        run, and can be started once the volume is free.
        """
        if not isinstance(container, objects.Container):
            return
        try:
            for volmap in at_start.waiting_of(context, container):
                self._attach_volume_at_start(context, container, volmap)
        except Exception as e:
            with excutils.save_and_reraise_exception():
                LOG.error("Container %(uuid)s not started, a volume of it "
                          "could not be attached: %(err)s",
                          {'uuid': container.uuid, 'err': e})
                container.status_reason = reasons.for_tenant(
                    e, reasons.VOLUME_NOT_ATTACHED)
                container.save(context)
                if container.auto_remove:
                    # It goes with a start that failed, as docker has
                    # it, whatever kept it from starting: the client of
                    # `docker run --rm` waits for it to be gone.
                    self._fail_container(context, container,
                                         container.status_reason)

    def _attach_volume_at_start(self, context, container, volmap):
        driver = self._get_driver(container)
        context = context.elevated()
        deadline = time.time() + CONF.volume.timeout_wait_volume_available
        while True:
            is_available, is_error = driver.is_volume_available(context,
                                                                volmap)
            if is_available:
                break
            if is_error:
                raise exception.VolumeNotPrepared(reasons.VOLUME_NOT_ATTACHED)
            if time.time() >= deadline:
                raise exception.VolumeInUse(volume=volmap.cinder_volume_id)
            time.sleep(1)
        LOG.info('Attaching volume %(volume)s to %(host)s as %(uuid)s starts',
                 {'volume': volmap.cinder_volume_id, 'host': CONF.host,
                  'uuid': container.uuid})
        try:
            driver.attach_volume(context, volmap, container=container)
        except Exception:
            with excutils.save_and_reraise_exception():
                if volmap.connection_info:
                    # Given back by the attach that failed. Left here, it
                    # would be taken for attached.
                    volmap.connection_info = None
                    volmap.save(context)

    def _release_volumes_of_stopped(self, context, container,
                                    not_started=False):
        """Let go of what a start attached, until the next start.

        And of the machine it ran in, where that goes on without it.

        not_started: it is one whose start failed, which is not running
        either, whatever its status says: its volumes stay its own on
        record (_fail_container) and are let go here in the same way, or
        no other container could mount them for as long as it is there.

        Never raises: the container has stopped whether or not its volume
        could be let go, and one that could not is held as it was -- the
        next start finds it attached, the next stop tries again.
        """
        if not isinstance(container, objects.Container):
            return
        if container.status != consts.STOPPED and not not_started:
            return
        driver = self._get_driver(container)
        if not driver.releases_volumes_of_stopped:
            return
        try:
            volmaps = at_start.attached_of(context, container)
        except Exception as e:
            LOG.warning('Could not read the volumes of stopped container '
                        '%(uuid)s: %(err)s',
                        {'uuid': container.uuid, 'err': e})
            return
        volmaps = [v for v in volmaps
                   if self._to_release(context, driver, container, v)]
        if not volmaps and not driver.machine_outlives_container:
            return
        try:
            driver.part_from_volumes(context, container)
        except Exception as e:
            LOG.warning('Stopped container %(uuid)s keeps its volumes and '
                        'the machine it ran in: %(err)s',
                        {'uuid': container.uuid, 'err': e})
            return
        for volmap in volmaps:
            try:
                self._release_volume(context, driver, container, volmap)
            except Exception as e:
                LOG.warning('Volume %(volume)s stays attached to stopped '
                            'container %(uuid)s: %(err)s',
                            {'volume': volmap.cinder_volume_id,
                             'uuid': container.uuid, 'err': e})

    @staticmethod
    def _to_release(context, driver, container, volmap):
        # ⚠️ Only one handed to the VM as a device. One the node mounted is
        # bound into the container from a directory dockerd makes again when
        # it is missing: unmounted, the next start that did not mount it
        # first would have the workload write to the node. A device's bind
        # source is refused by dockerd when it is gone.
        return (driver.uses_block_passthrough(container, volmap) and
                objects.VolumeMapping.count(
                    context, volume_id=volmap.volume_id) == 1)

    def _release_volume(self, context, driver, container, volmap):
        LOG.info('Detaching volume %(volume)s from %(host)s: %(uuid)s has '
                 'stopped, and attaches it when it starts',
                 {'volume': volmap.cinder_volume_id, 'host': CONF.host,
                  'uuid': container.uuid})
        driver.detach_volume(context.elevated(), volmap)
        # Without a connection it waits for a start, as before its first.
        volmap.connection_info = None
        volmap.save(context)

    def _release_after_exit(self, context, uuid):
        """The same for a container the runtime says ended by itself.

        True when it kept its volume only because it may be brought back:
        whoever found it stopped looks again.
        """
        @utils.synchronized(uuid)
        def release():
            container = self._fresh_record(
                objects.Container(context, uuid=uuid))
            if container is None or container.task_state:
                return
            if container.auto_remove:
                return
            if container.status != consts.STOPPED:
                return
            if self._may_be_started_by_the_runtime(container):
                return True
            self._release_volumes_of_stopped(context, container)

        return release()

    def _release_capsules_that_finished(self, context, capsules):
        """Give back what capsules that will not run again still hold.

        A finished capsule kept its VM, its volumes, its addresses and its
        share of the node until it was deleted, which for a pod of kubezun
        is an hour after it ended -- all of it so that a log file on the
        host could be read. The record and the logs stay; the rest goes
        at the first sweep that finds it finished.

        Not on the sweep itself: stopping a VM and detaching its volumes
        takes as long as they take, and the sweep is every capsule on the
        node -- the restart of a container that exited would wait behind
        the release of a pod that had nothing left to run.
        """
        driver = self.capsule_driver
        if not hasattr(driver, 'release_finished'):
            return
        under_way = self.__dict__.setdefault('_capsules_being_released',
                                             set())
        for capsule in capsules:
            try:
                if (capsule.uuid in under_way or
                        driver.is_released(capsule) or
                        not driver.finished(capsule)):
                    continue
                under_way.add(capsule.uuid)
                utils.spawn_worker(self._release_finished_capsule, context,
                                   capsule.uuid)
            except Exception as e:
                under_way.discard(capsule.uuid)
                LOG.warning('Could not start the release of finished '
                            'capsule %(uuid)s: %(err)s',
                            {'uuid': capsule.uuid, 'err': e})

    def _release_finished_capsule(self, context, uuid):
        try:
            self._do_release_finished_capsule(context, uuid)
        except Exception as e:
            # Left unmarked, so the next sweep comes back to it.
            LOG.warning('Could not release finished capsule %(uuid)s: '
                        '%(err)s', {'uuid': uuid, 'err': e})
        finally:
            self.__dict__.get('_capsules_being_released',
                              set()).discard(uuid)

    def _do_release_finished_capsule(self, context, uuid):
        driver = self.capsule_driver

        @utils.synchronized(uuid)
        def release():
            try:
                # Its own copy, read under the lock: a delete may have
                # come between the sweep's look and this.
                capsule = objects.Capsule.get_by_uuid(context, uuid)
            except exception.ContainerNotFound:
                return
            if capsule.task_state or capsule.host != self.host:
                return
            if driver.is_released(capsule) or not driver.finished(capsule):
                return
            LOG.info('Capsule %s has finished: releasing its sandbox, '
                     'addresses, volumes and share of the node', uuid)
            driver.release_finished(context, capsule)
            self._detach_volumes(context, capsule, reraise=True)
            # Marked once nothing of it is left on the node, and before
            # the accounting: a mark with no accounting is put right by
            # the next update of the node, which leaves a released
            # capsule out; accounting with no mark would be undone by it.
            capsule.status_detail = consts.CAPSULE_RELEASED
            capsule.save(context)
            try:
                rt = self._get_resource_tracker()
                rt.remove_usage_from_container(context, capsule, True)
            except Exception:
                LOG.exception('Could not remove the usage of %s; the next '
                              'update of this node will', uuid)
            self._release_allocation(context, capsule)

        release()

    def _release_those_found_stopped(self, context, containers):
        """The same for those a look at the runtime finds stopped.

        Which is how the end of a container is learnt under a driver with
        no events to listen to. Each is looked at once for as long as it
        stays stopped, and not by its change of status: whoever asks after
        a container has its record brought up to date, so the change is as
        often seen there as here.

        Not on the sweep, which would have the containers to be restarted
        wait while the machines of others are stopped; and one after
        another, as after a restart of this service it is every stopped
        container of the node.
        """
        seen = getattr(self, '_seen_stopped', set())
        stopped = {c.uuid for c in containers
                   if getattr(c, 'status', None) == consts.STOPPED}
        self._seen_stopped = set(stopped)
        if stopped - seen:
            utils.spawn_worker(self._release_each_after_exit, context,
                               stopped - seen)

    def _release_each_after_exit(self, context, uuids):
        for uuid in uuids:
            try:
                if self._release_after_exit(context, uuid) is True:
                    # Kept for a restart that may come. Found stopped
                    # again at the next look, it may have run and ended
                    # in between, for the last time.
                    self._seen_stopped.discard(uuid)
            except Exception as e:
                LOG.warning('Could not look at the volumes of container '
                            '%(uuid)s, found stopped: %(err)s',
                            {'uuid': uuid, 'err': e})

    def _may_be_started_by_the_runtime(self, container):
        """Whether a restart policy can bring the container back unasked.

        The runtime does that without a word to this service, which then
        could not attach the volume first. Any policy counts, whatever the
        exit code was: `on-failure` after a clean exit would not restart,
        and holding the volume then is the lesser mistake.

        A driver that restarts containers itself knows which it will, and
        says (brings_back).
        """
        brings_back = getattr(self._get_driver(container), 'brings_back',
                              None)
        if brings_back is not None:
            return brings_back(container)
        policy = container.restart_policy or {}
        return (policy.get('Name') or 'no') != 'no'

    def _detach_volume(self, context, container, volmap, reraise=True):
        if at_start.waiting(volmap):
            # Never attached. The volume may be another container's, whose
            # attachment a detach would take away.
            self._get_driver(container).forget_volume(context, volmap)
            volmap.destroy()
            return
        if volmap.volume_provider == 'cinder' and not volmap.connection_info:
            # Let go of already, when its capsule was taken from a host
            # without power and then written off: Cinder has no attachment
            # of it, and refuses to end one.
            volmap.destroy()
            return
        if volmap.host and volmap.host != self.host:
            # Attached by another host, which is off, to what this host
            # deletes for it. There is nothing of it here to take down,
            # and what that host has of it goes when that host is back.
            volmap.destroy()
            return
        if objects.VolumeMapping.count(
                context, volume_id=volmap.volume_id) == 1:
            context = context.elevated()
            try:
                self._get_driver(container).detach_volume(context, volmap)
            except Exception:
                with excutils.save_and_reraise_exception(reraise=reraise):
                    LOG.error("Failed to detach volume %(volume_id)s from "
                              "container %(container_id)s",
                              {'volume_id': volmap.cinder_volume_id,
                               'container_id': volmap.container_uuid})
                # Whoever asked goes on; the record stays. It is all that
                # knows the volume is still connected here and in use in
                # Cinder, and it went with the container: a device a
                # virtual machine had not let go of yet was left mapped,
                # for a person to find. let_go_of_volumes_left tries it
                # again.
                return False
        volmap.destroy()
        return True

    @wrap_container_event(prefix='compute')
    def _do_container_start(self, context, container,
                            to_be_tried_again=False):
        """Start a container, and write it down as failed when it does not.

        to_be_tried_again: by whoever calls, who says so itself. What is
        expected while a host comes back is then no error of this node's.
        """
        LOG.debug('Starting container: %s', container.uuid)
        with notifications.lifecycle(context, container, 'start',
                                     host=self.host), \
                self._update_task_state(context, container,
                                        consts.CONTAINER_STARTING):
            self._attach_volumes_at_start(context, container)
            try:
                # A runtime that will not restart an exited container may
                # rebuild it instead, and what comes back is then a new
                # container from the same image -- same address, same
                # volumes, nothing that was written inside it. The record
                # names one container id, so a changed id is the fact
                # itself, and no driver has to report it separately.
                was = container.container_id
                # NOTE(hongbin): capsule shouldn't reach here
                container = self.driver.start(context, container)
                container.started_at = timeutils.utcnow()
                container.save(context)
                if was and container.container_id != was:
                    notifications.notify(
                        context, container, 'rebuilt', host=self.host,
                        extra={'previous_container_id': was,
                               'reason': container.status_reason})
                return container
            except exception.DockerError as e:
                with excutils.save_and_reraise_exception():
                    if not to_be_tried_again:
                        LOG.error("Error occurred while calling Docker "
                                  "start API: %s", str(e))
                    self._fail_container(
                        context, container,
                        reasons.for_tenant(e, reasons.NOT_STARTED),
                        keeps_volumes=True)
            except Exception as e:
                with excutils.save_and_reraise_exception():
                    if not to_be_tried_again:
                        self._say_not_created("Unexpected exception: %s", e)
                    self._fail_container(
                        context, container,
                        reasons.for_tenant(e, reasons.NOT_STARTED),
                        keeps_volumes=True)

    @translate_exception
    def container_delete(self, context, container, force=False,
                         grace_period=None):
        capsule = isinstance(container, objects.Capsule)
        grace = (self._time_to_stop_in(container, force, grace_period)
                 if capsule else None)

        @utils.synchronized(container.uuid)
        def do_container_delete():
            try:
                do_it()
            finally:
                if capsule:
                    self.capsule_driver.forget_abandoned(container.uuid)

        def do_it():
            if not self._caught_up(container):
                return
            # Before the work, and from the record: this copy says Deleting
            # whatever it was, and afterwards Deleted. Something that never
            # started, or gave its allocation back when it failed, has no
            # last minute to count.
            held = notifications.held(self._fresh_record(container) or
                                      container)
            last, children = self._do_container_delete(
                context, container, force,
                **({} if grace is None else {'grace': grace}))
            # Sent from here rather than inside, because the delete runs in
            # a spawned thread and its caller has already returned: without
            # an end from the thread that did the work, a consumer never
            # learns the container finally went away.
            notifications.notify(
                context, container, 'delete', 'end', host=self.host,
                extra=dict({'held': held},
                           **({'last_reading': last} if last else {})),
                children_extra={uuid: {'last_reading': reading}
                                for uuid, reading in children.items()})

        # Before the spawn: a full pool would hold the delete back too, and
        # a create waiting on an init container is what fills it.
        if grace is not None:
            # One that is being stopped already, by a delete this one
            # queues behind, is told now of the time this one gives it;
            # and before a create is given up, which unmakes what it made
            # in that time.
            self.capsule_driver.hurry_stop(container.uuid, grace)
        if capsule:
            self.capsule_driver.abandon_create(container.uuid)
        if grace is None:
            utils.spawn_n(do_container_delete)
            return
        # ⚠️ Not in the pool: the wait is as long as a tenant chose, and a
        # few capsules told to take an hour would hold every other
        # operation of the node for it. On a thread of its own, as a
        # capsule running its init containers is; there are no more of
        # them than the node holds capsules.
        utils.spawn_worker(do_container_delete)

    @staticmethod
    def _time_to_stop_in(capsule, force, asked):
        """The seconds a capsule's containers get to stop, or None.

        What its delete says, before what its template asked for, and no
        more than this node allows. None is as it always was, no time at
        all: for one that asked for none, and for a forced delete.
        """
        if force:
            return None
        grace = capsule.grace_period if asked is None else asked
        if grace is None:
            return None
        return min(grace, CONF.compute.capsule_grace_period_max)

    def _do_container_delete(self, context, container, force, grace=None):
        LOG.debug('Deleting container: %s', container.uuid)
        # Sent before the work rather than after: once the row is gone
        # there is nothing left to describe, and a bill needs to know when
        # the container stopped costing.
        notifications.notify(context, container, 'delete', 'start',
                             host=self.host)
        # Before the work: once the runtime has removed it there is
        # nothing left to read, and a container gone between two polls
        # would otherwise never account for what it used.
        last = self._last_reading(context, container)
        children = self._last_readings_of_children(context, container)
        with self._update_task_state(context, container,
                                     consts.CONTAINER_DELETING):
            reraise = not force
            try:
                if isinstance(container, objects.Capsule):
                    self.capsule_driver.delete_capsule(
                        context, container, force,
                        **({} if grace is None else {'grace': grace}))
                elif isinstance(container, objects.Container):
                    self.driver.delete(context, container, force)
            except exception.DockerError as e:
                with excutils.save_and_reraise_exception(reraise=reraise):
                    LOG.error("Error occurred while calling Docker  "
                              "delete API: %s", str(e))
                    notifications.notify_error(context, container, 'delete',
                                               e, host=self.host)
                    self._fail_container(
                        context, container,
                        reasons.for_tenant(e, reasons.NOT_DELETED))
            except Exception as e:
                with excutils.save_and_reraise_exception(reraise=reraise):
                    LOG.exception("Unexpected exception: %s", str(e))
                    notifications.notify_error(context, container, 'delete',
                                               e, host=self.host)
                    self._fail_container(
                        context, container,
                        reasons.for_tenant(e, reasons.NOT_DELETED))

            self._detach_volumes(context, container, reraise=reraise)

        # The container is gone by now, so nothing below may keep its record:
        # a record with nothing behind it cannot be deleted by any retry the
        # tenant has, and it counts against their quota. What is not given
        # back here is not lost. The usage is worked out again from the
        # database on every update, and the sweep collects the allocation.
        try:
            rt = self._get_resource_tracker()
            rt.remove_usage_from_container(context, container, True)
        except Exception:
            LOG.exception("Could not remove the usage of %s; the next update "
                          "of this node will", container.uuid)
        self._release_allocation(context, container)
        container.destroy(context)
        return last, children

    def _last_reading(self, context, container):
        """What the runtime says this used, read just before it goes.

        Only when a notification would carry it: reading the runtime is
        work a deployment that does not listen should not pay for.
        Never raises -- a reading that cannot be had is left out, and the
        operation goes on.
        """
        if not notifications.enabled():
            return None
        try:
            if isinstance(container, objects.Capsule):
                found = self.capsule_driver.sample_capsules(context,
                                                            [container])
            else:
                found = self.driver.sample_counters(context, [container])
        except Exception as exc:                            # noqa: BLE001
            LOG.debug('no last reading of %s: %s', container.uuid, exc)
            return None
        return found.get(container.uuid)

    def _last_readings_of_children(self, context, container):
        if (not isinstance(container, objects.Capsule) or
                not notifications.enabled()):
            return {}
        children = (list(container.containers or []) +
                    list(container.init_containers or []))
        if not children:
            return {}
        try:
            return self.capsule_driver.sample_counters(context, children)
        except Exception as exc:                            # noqa: BLE001
            LOG.debug('no last readings in %s: %s', container.uuid, exc)
            return {}

    def add_security_group(self, context, container, security_group):
        @utils.synchronized(container.uuid)
        def do_add_security_group():
            if not self._caught_up(container):
                return
            self._add_security_group(context, container, security_group)

        utils.spawn_n(do_add_security_group)

    @wrap_exception()
    @wrap_container_event(prefix='compute',
                          finish_action=container_actions.ADD_SECURITY_GROUP)
    def _add_security_group(self, context, container, security_group):
        LOG.debug('Adding security_group to container: %s', container.uuid)
        with self._update_task_state(context, container, consts.SG_ADDING):
            # NOTE(hongbin): capsule shouldn't reach here
            self.driver.add_security_group(context, container, security_group)
            container.security_groups += [security_group]
            container.save(context)

    def remove_security_group(self, context, container, security_group):
        @utils.synchronized(container.uuid)
        def do_remove_security_group():
            if not self._caught_up(container):
                return
            self._remove_security_group(context, container, security_group)

        utils.spawn_n(do_remove_security_group)

    @wrap_exception()
    @wrap_container_event(
        prefix='compute',
        finish_action=container_actions.REMOVE_SECURITY_GROUP)
    def _remove_security_group(self, context, container, security_group):
        LOG.debug('Removing security_group from container: %s', container.uuid)
        with self._update_task_state(context, container, consts.SG_REMOVING):
            # NOTE(hongbin): capsule shouldn't reach here
            self.driver.remove_security_group(context, container,
                                              security_group)
            container.security_groups = list(set(container.security_groups)
                                             - set([security_group]))
            container.save(context)

    #: States an operation is moving a container through; the record, not
    #: the runtime, says where it stands until the operation is done.
    _IN_TRANSITION = (consts.CREATING, consts.REBUILDING, consts.DELETING)

    def _owned_by_an_operation(self, container):
        return (container.task_state is not None or
                container.status in self._IN_TRANSITION)

    def _fresh_record(self, container):
        """The container as the database holds it now, or None if gone."""
        try:
            return container.__class__.get_by_uuid(
                context.get_admin_context(all_projects=True), container.uuid)
        except exception.ContainerNotFound:
            return None

    #: What can be kept and compared for nothing: a value of one of
    #: these cannot be changed where it is.
    _PLAIN = (str, int, float, bool, type(None), datetime.datetime)

    @classmethod
    def _as_held(cls, container):
        """What the container's plain fields hold, and which it is to change.

        Only the plain ones. A dict may be changed where it is and set
        again, the same object then and not the same, and to tell that
        it has to be copied: copying every field of a container cost
        more than the write it was to save. A field that is not plain
        and is set is taken to have moved, as all were before.
        """
        values = {}
        for name in container.fields:
            if container.obj_attr_is_set(name):
                value = getattr(container, name)
                if isinstance(value, cls._PLAIN):
                    values[name] = value
        return values, set(container.obj_what_changed())

    @staticmethod
    def _forget_what_did_not_move(container, held):
        """Leave as changes only what a look at the runtime moved.

        A field is changed by being set, to whatever. A driver that finds
        a running container running sets its status to Running, and the
        record then had a change to write: every show read the record
        again and wrote it under its row's lock, the same values over
        themselves. That was most of what a node did for a show, and
        shows of one container waited on each other for the lock.
        """
        values, before = held
        same = [name for name in container.obj_what_changed()
                if name not in before and name in values and
                getattr(container, name) == values[name]]
        if same:
            container.obj_reset_changes(same)

    @translate_exception
    def container_show(self, context, container):
        LOG.debug('Showing container: %s', container.uuid)
        # While an operation is under way the runtime is mid-change: a
        # rebuild has removed the old container and not yet made the new
        # one. Reading it then and writing the result back set the record
        # to whatever the runtime said at that instant -- Running again
        # right after the API had said Rebuilding (so a stop was let
        # through), then Error on the 404 in between, with the 404 left in
        # status_reason after the rebuild had succeeded. The operation owns
        # the record until it is done; a show reports what it says.
        if self._owned_by_an_operation(container):
            return container
        try:
            # NOTE(hongbin): capsule shouldn't reach here
            held = self._as_held(container)
            # Someone is asking: not kept behind a start, where the
            # driver can tell (see DockerDriver.show_without_waiting).
            show = getattr(self.driver, 'show_without_waiting',
                           self.driver.show)
            container = show(context, container)
            self.release_volumes_of_removed(context, container)
            self._forget_what_did_not_move(container, held)
            if container.obj_what_changed():
                # An operation may have begun while the runtime was asked.
                current = self._fresh_record(container)
                if current is not None and \
                        not self._owned_by_an_operation(current):
                    if container.save(context, if_unmoved=True) is False:
                        # Somebody wrote a later look while the runtime
                        # was being asked: theirs is what the record
                        # says, and what is shown.
                        return current
            return container
        except exception.DockerError as e:
            LOG.error("Error occurred while calling Docker show API: %s",
                      str(e))
            raise
        except Exception as e:
            LOG.exception("Unexpected exception: %s", str(e))
            raise

    @wrap_exception()
    @wrap_container_event(prefix='compute',
                          finish_action=container_actions.REBOOT)
    def _do_container_reboot(self, context, container, timeout):
        LOG.debug('Rebooting container: %s', container.uuid)
        # Versioned only: the unversioned notifications never had a reboot,
        # and ceilometer reads those as they are.
        with notifications.lifecycle(context, container, 'reboot',
                                     host=self.host, legacy=False), \
                self._update_task_state(context, container,
                                        consts.CONTAINER_REBOOTING):
            self._attach_volumes_at_start(context, container)
            # NOTE(hongbin): capsule shouldn't reach here
            container = self.driver.reboot(context, container, timeout)
            container.started_at = timeutils.utcnow()
            container.save(context)
            return container

    def container_reboot(self, context, container, timeout):
        @utils.synchronized(container.uuid)
        def do_container_reboot():
            if not self._caught_up(container):
                return
            self._do_container_reboot(context, container, timeout)

        utils.spawn_n(do_container_reboot)

    @wrap_exception()
    @wrap_container_event(prefix='compute',
                          finish_action=container_actions.STOP)
    def _do_container_stop(self, context, container, timeout, signal=None):
        LOG.debug('Stopping container: %s', container.uuid)
        # Read before stopping: a stopped container's counters are gone.
        last = self._last_reading(context, container)
        with notifications.lifecycle(
                context, container, 'stop', host=self.host,
                end_extra={'last_reading': last} if last else None), \
                self._update_task_state(context, container,
                                        consts.CONTAINER_STOPPING):
            # NOTE(hongbin): capsule shouldn't reach here
            if signal:
                container = self.driver.stop(context, container, timeout,
                                             signal=signal)
            else:
                container = self.driver.stop(context, container, timeout)
        # After the stop is told: letting go waits for the VM to close the
        # device, and whoever asked for the stop is not waiting for that.
        self._release_volumes_of_stopped(context, container)
        return container

    def container_stop(self, context, container, timeout, signal=None):
        @utils.synchronized(container.uuid)
        def do_container_stop():
            if not self._caught_up(container):
                return
            self._do_container_stop(context, container, timeout,
                                    signal=signal)

        utils.spawn_n(do_container_stop)

    def _caught_up(self, container):
        """Bring a queued operation's container up to date; False if gone.

        Operations on one container queue for its lock, and each was handed
        the record as it stood when the request came in. One that waited
        behind another works on what that one left: a delete queued behind
        a rebuild carried the id of the docker container the rebuild had
        replaced, found it gone, took the 404 for "already deleted" and
        dropped the record -- and the rebuilt container ran on with nothing
        to say it existed. Re-read the record once the lock is held; if the
        container went away meanwhile, there is nothing left to do.
        """
        current = self._fresh_record(container)
        if current is None:
            LOG.info('Container %s was deleted while this operation waited '
                     'for it; nothing to do', container.uuid)
            return False
        # The status the API set on the way in (a delete does not save its
        # Deleting) is the intent this operation carries out; keep it.
        keep_status = (container.obj_attr_is_set('status') and
                       container.status in (consts.DELETING,
                                            consts.REBUILDING))
        for field in container.fields:
            if field == 'status' and keep_status:
                continue
            if not current.obj_attr_is_set(field):
                continue
            if (not container.obj_attr_is_set(field) or
                    getattr(container, field) != getattr(current, field)):
                setattr(container, field, getattr(current, field))
        return True

    def _update_container_state(self, context, container, container_status):
        if container.status != container_status:
            container.status = container_status
            container.save(context)

    def container_rebuild(self, context, container, run):
        @utils.synchronized(container.uuid)
        def do_container_rebuild():
            if not self._caught_up(container):
                return
            self._do_container_rebuild(context, container, run)

        utils.spawn_n(do_container_rebuild)

    @wrap_container_event(prefix='compute',
                          finish_action=container_actions.REBUILD)
    def _do_container_rebuild(self, context, container, run):
        LOG.info("start to rebuild container: %s", container.uuid)
        with notifications.lifecycle(context, container, 'rebuild',
                                     host=self.host, legacy=False), \
                self._update_task_state(context, container,
                                        consts.CONTAINER_REBUILDING):
            vol_info = {container.uuid: self._get_vol_info(context, container)}
            try:
                network_info = self._get_network_info(context, container)
            except Exception as e:
                with excutils.save_and_reraise_exception():
                    self._fail_container(
                        context, container,
                        reasons.for_tenant(e, reasons.NOT_REBUILT))
            # NOTE(hongbin): capsule shouldn't reach here
            if self.driver.check_container_exist(container):
                for addr in container.addresses.values():
                    for port in addr:
                        port['preserve_on_delete'] = True

                try:
                    # NOTE(hongbin): capsule shouldn't reach here
                    self.driver.delete(context, container, True)
                except Exception as e:
                    with excutils.save_and_reraise_exception():
                        LOG.error("Rebuild container: %s failed, "
                                  "reason of failure is: %s",
                                  container.uuid,
                                  str(e))
                        self._fail_container(
                            context, container,
                            reasons.for_tenant(e, reasons.NOT_REBUILT))

            try:
                created_container = self._do_container_create_base(
                    context, container, network_info, vol_info)
                created_container.status = consts.CREATED
                created_container.status_reason = None
                created_container.save(context)
            except Exception as e:
                with excutils.save_and_reraise_exception():
                    LOG.error("Rebuild container:%s failed, "
                              "reason of failure is: %s", container.uuid, e)
                    self._fail_container(
                        context, container,
                        reasons.for_tenant(e, reasons.NOT_REBUILT))

            LOG.info("rebuild container: %s success", created_container.uuid)
            if run:
                self._do_container_start(context, created_container)

    def _get_vol_info(self, context, container):
        return objects.VolumeMapping.list_by_container(context,
                                                       container.uuid)

    def _get_network_info(self, context, container):
        neutron_api = neutron.NeutronAPI(context)
        network_info = []
        for network_id in container.addresses:
            try:
                addr_info = container.addresses[network_id][0]
                port_id = addr_info.get('port')
                neutron_api.get_neutron_port(port_id)
                network = neutron_api.get_neutron_network(network_id)
            except exception.PortNotFound:
                LOG.exception("The port: %s used by the source container "
                              "does not exist, can not rebuild", port_id)
                raise
            except exception.NetworkNotFound:
                LOG.exception("The network: %s used by the source container "
                              "does not exist, can not rebuild", network_id)
                raise
            except Exception as e:
                LOG.exception("Unexpected exception: %s", e)
                raise
            preserve_info = addr_info.get('preserve_on_delete')
            network_info.append({'network': network_id,
                                 'port': port_id,
                                 'router:external':
                                     network.get('router:external'),
                                 'shared': network.get('shared'),
                                 'fixed_ip': '',
                                 'preserve_on_delete': preserve_info})
        return network_info

    def container_start(self, context, container):
        @utils.synchronized(container.uuid)
        def do_container_start():
            if not self._caught_up(container):
                return
            try:
                with utils.FinishAction(context, container_actions.START,
                                        container.uuid):
                    self._do_container_start(context, container)
            except exception.ImagePullRefused:
                # A stopped container is made again from its image, which
                # may have grown past its disk since. An answer, on the
                # container and its action by now, as it is for a create.
                pass

        utils.spawn_n(do_container_start)

    @wrap_exception()
    @wrap_container_event(prefix='compute',
                          finish_action=container_actions.PAUSE)
    def _do_container_pause(self, context, container):
        LOG.debug('Pausing container: %s', container.uuid)
        with notifications.lifecycle(context, container, 'pause',
                                     host=self.host), \
                self._update_task_state(context, container,
                                        consts.CONTAINER_PAUSING):
            # NOTE(hongbin): capsule shouldn't reach here
            container = self.driver.pause(context, container)
            return container

    def container_pause(self, context, container):
        @utils.synchronized(container.uuid)
        def do_container_pause():
            if not self._caught_up(container):
                return
            self._do_container_pause(context, container)

        utils.spawn_n(do_container_pause)

    @wrap_exception()
    @wrap_container_event(prefix='compute',
                          finish_action=container_actions.UNPAUSE)
    def _do_container_unpause(self, context, container):
        LOG.debug('Unpausing container: %s', container.uuid)
        with notifications.lifecycle(context, container, 'unpause',
                                     host=self.host), \
                self._update_task_state(context, container,
                                        consts.CONTAINER_UNPAUSING):
            # NOTE(hongbin): capsule shouldn't reach here
            container = self.driver.unpause(context, container)
            return container

    def container_unpause(self, context, container):
        @utils.synchronized(container.uuid)
        def do_container_unpause():
            if not self._caught_up(container):
                return
            self._do_container_unpause(context, container)

        utils.spawn_n(do_container_unpause)

    @messaging.expected_exceptions(exception.LogsRemoved)
    @translate_exception
    def container_logs(self, context, container, stdout, stderr,
                       timestamps, tail, since):
        LOG.debug('Showing container logs: %s', container.uuid)
        try:
            # A capsule's container is served by the capsule driver, which on a
            # host running docker for containers is a different one.
            return self._long_answers.give(
                self._get_driver(container).show_logs(
                    context, container, stdout=stdout, stderr=stderr,
                    timestamps=timestamps, tail=tail, since=since))
        except exception.LogsRemoved:
            # Answered as that: nothing went wrong here.
            raise
        except exception.DockerError as e:
            LOG.error("Error occurred while calling Docker logs API: %s",
                      str(e))
            raise
        except Exception as e:
            LOG.exception("Unexpected exception: %s", str(e))
            raise

    # The caller's to fix, and answered as such: the RPC server logs
    # these at DEBUG instead of at ERROR with a stack, once per call.
    @messaging.expected_exceptions(exception.Conflict, exception.Invalid)
    @translate_exception
    def container_exec(self, context, container, command, run, interactive,
                       detach=False, timeout=None):
        LOG.debug('Executing command in container: %s', container.uuid)
        try:
            # By the container's own type, not by which driver this service
            # was configured with: a capsule's container is served by the
            # capsule driver even on a host whose container driver is
            # something else, and reaching the wrong one execs into nothing.
            driver = self._get_driver(container)
            left_running = getattr(driver, 'execute_left_running', None)
            if run and detach and left_running is not None:
                # A runtime with no exec to make first and start after:
                # the command is started in one go, and has no id.
                left_running(context, container, command)
                return {"output": None,
                        "exit_code": None,
                        "exec_id": None,
                        "token": None}
            exec_id = driver.execute_create(context, container, command,
                                            interactive)
            if run and detach:
                # Started and left running (1.54): nothing to wait for,
                # so no output and no exit code yet -- the exec id is
                # what a caller asks about later.
                driver.execute_detached(exec_id)
                return {"output": None,
                        "exit_code": None,
                        "exec_id": exec_id,
                        "token": None}
            if run:
                # Only when asked for (1.57): a driver that predates it
                # still takes the call it always took.
                extra = {'timeout': timeout} if timeout else {}
                output, exit_code = driver.execute_run(exec_id, command,
                                                       **extra)
                if not isinstance(output, exec_output.ExecOutput):
                    # A driver that returns one blob, as all did before.
                    output = exec_output.ExecOutput.from_combined(output)
                # Base64 on the wire, see ExecOutput.as_wire; the API makes
                # the caller's fields from it.
                reply = output.as_wire()
                reply.update({"exit_code": exit_code,
                              "exec_id": None,
                              "token": None})
                return reply
            else:
                token = uuidutils.generate_uuid()
                # Where the session actually lives. A runtime that serves its
                # own streams answers with a URL of its own -- on this node's
                # loopback, which is why something on this node has to proxy
                # it -- and only a daemon-backed driver falls back to a
                # configured endpoint.
                url = getattr(driver, 'exec_stream_url',
                              lambda h: None)(exec_id)
                if not url:
                    # Refused rather than filled in with the daemon's own
                    # address, which is what stood here. That address is
                    # not a session: it has no path, its scheme is not one
                    # a websocket client will dial, and the proxy that
                    # ends up holding it fails with a message about a
                    # scheme rather than about exec. A runtime that serves
                    # no websocket for exec cannot hold an interactive one
                    # -- docker is such a runtime, its exec being an HTTP
                    # upgrade on /exec/{id}/start and attach the only
                    # websocket it offers -- and saying so lets a caller
                    # run the command the other way instead of watching a
                    # session that was never going to work.
                    raise exception.Conflict(_(
                        'this container runtime serves no interactive '
                        'exec session; run the command without one, or '
                        'attach to a container created with -i'))
                exec_instace = objects.ExecInstance(
                    context, container_id=container.id, exec_id=exec_id,
                    url=url, token=token)
                exec_instace.create(context)
                return {'output': None,
                        'exit_code': None,
                        'exec_id': exec_id,
                        'token': token,
                        # Which proxy to reach this session through. It is
                        # this node's, and only this node's: the runtime
                        # serves the stream on loopback here, so the proxy
                        # that can reach it runs here too. The API cannot
                        # know that from its own configuration -- it would
                        # name its own host, which serves nothing.
                        'proxy_base': CONF.websocket_proxy.base_url}
        except (exception.Conflict, exception.Invalid) as e:
            # The caller's to fix -- a container that is not running, a
            # command that ran too long -- and answered as such; not ours
            # to log with a stack.
            LOG.info('Exec in container %s refused: %s', container.uuid, e)
            raise
        except exception.DockerError as e:
            LOG.error("Error occurred while calling Docker exec API: %s",
                      str(e))
            raise
        except Exception as e:
            LOG.exception("Unexpected exception: %s", str(e))
            raise

    # The caller's to fix, and answered as such: the RPC server logs
    # these at DEBUG instead of at ERROR with a stack, once per call.
    @messaging.expected_exceptions(exception.Conflict, exception.Invalid)
    @translate_exception
    def container_exec_stream(self, context, container, command, stdin,
                              **session):
        """Make a command for zun-wsproxy to start and stream (1.59).

        Made, not started: nothing runs until a client reaches the proxy,
        so a caller that never connects costs the runtime an exec record
        and no process.
        """
        LOG.debug('Making a streamed exec in container: %s', container.uuid)
        driver = self._get_driver(container)
        target = driver.execute_create_stream(context, container, command,
                                              stdin, **session)
        return {'exec_id': target.get('exec_id'),
                'target': target,
                # This node's proxy, as for an interactive session.
                'proxy_base': CONF.websocket_proxy.base_url}

    @translate_exception
    def container_attach_stream(self, context, container, logs=False):
        """Where zun-wsproxy attaches to a container (1.67)."""
        LOG.debug('Naming the attach stream of container: %s',
                  container.uuid)
        driver = self._get_driver(container)
        target = getattr(driver, 'attach_stream_target', None)
        if target is None:
            raise exception.Invalid(_(
                'this container\'s runtime has no attach stream'))
        return {'target': target(context, container, logs=logs),
                'proxy_base': CONF.websocket_proxy.base_url}

    def container_exec_kill(self, context, exec_id):
        """Kill a streamed command its client left, or that ran too long.

        Cast by zun-wsproxy for the runtimes that do not end a command when
        its stream ends -- docker -- with the exec id the token carried.
        """
        LOG.debug('Killing streamed exec %s', exec_id)
        try:
            self.driver.execute_kill(exec_id)
        except Exception as e:
            LOG.warning('Could not kill streamed exec %(id)s: %(err)s',
                        {'id': exec_id, 'err': e})

    @translate_exception
    def container_exec_resize(self, context, exec_id, height, width):
        LOG.debug('Resizing the tty session used by the exec: %s', exec_id)
        try:
            # NOTE(hongbin): capsule shouldn't reach here
            return self.driver.execute_resize(exec_id, height, width)
        except exception.DockerError as e:
            LOG.error("Error occurred while calling Docker exec API: %s",
                      str(e))
            raise
        except Exception as e:
            LOG.exception("Unexpected exception: %s", str(e))
            raise

    @wrap_exception()
    @wrap_container_event(prefix='compute',
                          finish_action=container_actions.KILL)
    def _do_container_kill(self, context, container, signal):
        LOG.debug('Killing a container: %s', container.uuid)
        with notifications.lifecycle(context, container, 'kill',
                                     host=self.host, legacy=False), \
                self._update_task_state(context, container,
                                        consts.CONTAINER_KILLING):
            # NOTE(hongbin): capsule shouldn't reach here
            container = self.driver.kill(context, container, signal)
        if getattr(container, 'status', None) == consts.STOPPED:
            # Ended by the kill, which the driver says: it lets go of its
            # volumes as one that was stopped does. Left to the next look
            # at what runs here, it kept them for up to a minute, in which
            # another container was refused them. Whatever its restart
            # policy, as after a stop: a kill that ends a container is its
            # owner's, and no runtime brings back what its owner ended.
            self._release_volumes_of_stopped(context, container)
        return container

    def container_kill(self, context, container, signal):
        @utils.synchronized(container.uuid)
        def do_container_kill():
            if not self._caught_up(container):
                return
            self._do_container_kill(context, container, signal)

        utils.spawn_n(do_container_kill)

    @translate_exception
    def container_update(self, context, container, patch):
        # Only a change of cpu, memory or swap reaches a compute node, so
        # this is a resize: nova's resize.start/end, the one operation that
        # changes what a container costs while it lives. A meter reading
        # allocation from the lifecycle then needs no state-change update,
        # which also fires for a record not yet placed or never started.
        if patch and set(patch) <= {'restart_policy'}:
            # A restart policy alone: nothing of what the container
            # costs has changed, and a resize told of it would be read
            # as one.
            return self._do_container_update(context, container, patch)
        with notifications.lifecycle(context, container, 'resize',
                                     host=self.host):
            return self._do_container_update(context, container, patch)

    def _do_container_update(self, context, container, patch):
        LOG.debug('Updating a container: %s', container.uuid)
        old_container = container.obj_clone()
        # Update only the fields that have changed
        for field, patch_val in patch.items():
            if getattr(container, field) != patch_val:
                setattr(container, field, patch_val)

        try:
            rt = self._get_resource_tracker()
            # TODO(hongbin): limits should be populated by scheduler
            # FIXME(hongbin): rt.compute_node could be None
            cpu_limit = (rt.compute_node.cpus *
                         self.driver.get_cpu_allocation_ratio())
            memory_limit = (rt.compute_node.mem_total *
                            self.driver.get_ram_allocation_ratio())
            limits = {'cpu': cpu_limit,
                      'memory': memory_limit}
            if container.cpu_policy == 'dedicated':
                limits['cpuset'] = self._get_cpuset_limits(rt.compute_node,
                                                           container)
            with rt.container_update_claim(context, container, old_container,
                                           limits):
                # NOTE(hongbin): capsule shouldn't reach here
                self.driver.update(context, container)
                container.save(context)
            return container
        except exception.ResourcesUnavailable as e:
            with excutils.save_and_reraise_exception():
                LOG.exception("Update container resource claim failed: %s",
                              str(e))
        except exception.DockerError as e:
            LOG.error("Error occurred while calling docker API: %s",
                      str(e))
            raise

    @translate_exception
    def container_attach(self, context, container):
        LOG.debug('Get websocket url from the container: %s', container.uuid)
        try:
            driver = self._get_driver(container)
            url = driver.get_websocket_url(context, container)
            token = uuidutils.generate_uuid()
            container.websocket_url = url
            container.save(context)
            # Added to the row's, not saved over them: this copy of the
            # container was read before whoever else is attaching wrote
            # theirs, and saving the field would take their token away.
            dbapi.hold_console_token(context, container.uuid,
                                     console_token.ATTACH, token)
            # Which proxy reaches this session, said by the node that knows.
            # A runtime serving its own streams puts them on this node's
            # loopback; the API host's own setting names a proxy that serves
            # nothing. Same correction the interactive exec path needed.
            return {'token': token,
                    'proxy_base': CONF.websocket_proxy.base_url}
        except Exception as e:
            LOG.error("Error occurred while calling "
                      "get websocket url function: %s",
                      str(e))
            raise

    @messaging.expected_exceptions(exception.LogsRemoved)
    @translate_exception
    def container_logs_apart(self, context, container, timestamps, tail,
                             since):
        """The logs as [[stream, data], ...] in the order written (1.78)."""
        LOG.debug('Showing container logs, streams apart: %s',
                  container.uuid)
        try:
            return self._long_answers.give(
                self._get_driver(container).show_logs(
                    context, container, stdout=True, stderr=True,
                    timestamps=timestamps, tail=tail, since=since,
                    apart=True))
        except exception.LogsRemoved:
            raise
        except exception.DockerError as e:
            LOG.error("Error occurred while calling Docker logs API: %s",
                      str(e))
            raise
        except Exception as e:
            LOG.exception("Unexpected exception: %s", str(e))
            raise

    @messaging.expected_exceptions(exception.Conflict)
    @translate_exception
    def container_logs_more(self, context, container, token, number):
        """The next part of a log too long for one message."""
        return self._long_answers.more(token, number)

    @translate_exception
    def container_logs_url(self, context, container, stdout, stderr):
        LOG.debug('Get logs stream url for the container: %s', container.uuid)
        try:
            driver = self._get_driver(container)
            url = driver.get_logs_url(context, container,
                                      stdout=stdout, stderr=stderr)
            token = uuidutils.generate_uuid()
            # Kept apart from the attach session. Being followed while
            # someone is attached is ordinary, and one slot for both means
            # whichever started second makes the other's token a stranger's.
            container.logs_url = url
            container.save(context)
            # Added, for the reason the attach path above gives: two
            # followers opened at one moment each need theirs to work.
            dbapi.hold_console_token(context, container.uuid,
                                     console_token.LOGS, token)
            # Which proxy reaches this session, said by the node that knows,
            # for the reason the attach path above gives.
            return {'token': token,
                    'proxy_base': CONF.websocket_proxy.base_url}
        except Exception as e:
            LOG.error("Error occurred while getting the logs stream url: %s",
                      str(e))
            raise

    @translate_exception
    def container_resize(self, context, container, height, width):
        LOG.debug('Resize tty to the container: %s', container.uuid)
        if container.tty is False:
            # No terminal, so nothing to size, and not an error: a client
            # sizes what it attaches to without asking whether there is
            # one. runc succeeds at nothing; Kata refuses ("no tty"), and
            # that was a 500 to the client and a stack here every attach.
            return container
        try:
            # NOTE(hongbin): capsule shouldn't reach here
            if container.status != consts.RUNNING:
                self.driver.resize_at_start(context, container, height,
                                            width)
                return container
            container = self.driver.resize(context, container, height, width)
            return container
        except exception.DockerError as e:
            LOG.error("Error occurred while calling docker "
                      "resize API: %s",
                      str(e))
            raise

    @translate_exception
    def container_top(self, context, container, ps_args):
        LOG.debug('Displaying the running processes inside the container: %s',
                  container.uuid)
        try:
            # NOTE(hongbin): capsule shouldn't reach here
            return self.driver.top(context, container, ps_args)
        except exception.DockerError as e:
            LOG.error("Error occurred while calling Docker top API: %s",
                      str(e))
            raise
        except Exception as e:
            LOG.exception("Unexpected exception: %s", str(e))
            raise

    @messaging.expected_exceptions(exception.Conflict, exception.Invalid)
    @translate_exception
    def container_get_archive(self, context, container, path, encode_data,
                              stat_only=False):
        LOG.debug('Copying resource from the container: %s', container.uuid)
        try:
            # NOTE(hongbin): capsule shouldn't reach here
            extra = {'stat_only': True} if stat_only else {}
            filedata, stat = self.driver.get_archive(context, container, path,
                                                     **extra)
            if encode_data:
                filedata = utils.encode_file_data(filedata)
            return filedata, stat
        except (exception.Conflict, exception.Invalid):
            # The caller's to fix, and answered as such.
            raise
        except exception.DockerError as e:
            LOG.error(
                "Error occurred while calling Docker get_archive API: %s",
                str(e))
            raise
        except Exception as e:
            LOG.exception("Unexpected exception: %s", str(e))
            raise

    @messaging.expected_exceptions(exception.Conflict, exception.Invalid)
    @translate_exception
    def container_put_archive(self, context, container, path, data,
                              decode_data, options=None):
        LOG.debug('Copying resource to the container: %s', container.uuid)
        if decode_data:
            data = utils.decode_file_data(data)
        try:
            # NOTE(hongbin): capsule shouldn't reach here
            if options:
                return self.driver.put_archive(context, container, path,
                                               data, **options)
            return self.driver.put_archive(context, container, path, data)
        except (exception.Conflict, exception.Invalid):
            # The caller's to fix, and answered as such.
            raise
        except exception.DockerError as e:
            LOG.error(
                "Error occurred while calling Docker put_archive API: %s",
                str(e))
            raise
        except Exception as e:
            LOG.exception("Unexpected exception: %s", str(e))
            raise

    @translate_exception
    def capsule_extend_volume(self, context, capsule, volume_id, requested_gib):
        """Grow a capsule's block volume after Cinder has grown it.

        ⚠️ The caller has already extended the volume; this is the half that
        can only be done where the volume is attached. os-brick makes the
        kernel see the new size and the filesystem is grown on top of it --
        and until that happens the pod sees the old size however large the
        volume is, which is indistinguishable from an expansion that did not
        work.
        """
        LOG.debug('Extending volume %(vol)s of capsule %(cap)s to %(gib)sGiB',
                  {'vol': volume_id, 'cap': capsule.uuid, 'gib': requested_gib})
        # ⚠️ A capsule's volumes belong to the containers inside it, not to the
        # capsule: that is how they are attached (_attach_volumes_for_capsule),
        # so it is how they have to be found. Looking them up under the
        # capsule's own uuid finds nothing and reads as "not attached here".
        driver = self._get_driver(capsule)
        found = False
        for c in list(capsule.init_containers or []) + list(capsule.containers or []):
            for volmap in objects.VolumeMapping.list_by_container(context, c.uuid):
                if volmap.cinder_volume_id != volume_id:
                    continue
                driver.extend_volume(context.elevated(), volmap,
                                     int(requested_gib),
                                     sandbox_id=capsule.container_id)
                found = True
        if not found:
            raise exception.ZunException(_(
                'capsule %(cap)s has no volume %(vol)s attached here')
                % {'cap': capsule.uuid, 'vol': volume_id})

    def capsule_update_file(self, context, capsule, container_path, contents):
        """Replace the contents of one of a capsule's file volumes, in place.

        A capsule's file volumes are written once, when it is built, and a
        capsule cannot be changed afterwards -- so a file that has to change
        while the workload runs had no way to. The case that forces this is a
        service account token: it expires, and the alternatives are all worse.
        Recreating the capsule restarts the workload and takes its address with
        it. Running a command inside the container to rewrite the file needs a
        shell, and the images most worth running do not have one -- a
        distroless image has no `sh`, so that path fails on exactly the
        well-built images it would matter most for.

        The file is written where it already is, not replaced. It is bind
        mounted into the container, so truncating and rewriting is seen there
        immediately; creating a new file and renaming it over the old one
        breaks the mount, and the container would go on reading the file that
        is no longer there.

        Only a local file volume can be rewritten. A Cinder volume is a block
        device and this is not what it means to write to one.
        """
        # ⚠️ Found under the containers inside, as in capsule_extend_volume:
        # under the capsule's own uuid there is never anything.
        members = (list(capsule.init_containers or []) +
                   list(capsule.containers or []))
        volmaps = [
            volmap for member in members
            for volmap in objects.VolumeMapping.list_by_container(
                context, member.uuid)
            if volmap.container_path == container_path]
        if not volmaps:
            raise exception.VolumeMappingNotFound(
                volume_mapping=container_path)
        if any(volmap.volume.volume_provider != 'local'
               for volmap in volmaps):
            raise exception.Invalid(
                _('%(path)s is not a file volume') % {
                    'path': container_path})
        # A file several containers mount is one file. Two files that only
        # share a path are not, and the caller did not say which it means.
        if len({volmap.volume_id for volmap in volmaps}) > 1:
            raise exception.Invalid(
                _('Containers of the capsule have different files at '
                  '%(path)s') % {'path': container_path})
        volmap = volmaps[0]
        self._get_driver(capsule).update_file_volume(context, volmap,
                                                     contents)
        volmap.contents = contents
        volmap.save(context)

    @translate_exception
    def capsule_stats(self, context, capsule):
        """Resource usage of every container in a capsule.

        Separate from container_stats because a capsule is not a container
        here: it is a sandbox holding several, and the answer is per-container.
        A capsule driver that cannot report usage says so, rather than
        answering an empty set that reads as "running and using nothing".

        The answer carries the capsule's network counters beside the list:
        every container in a capsule shares one namespace, so the bytes are
        the capsule's and there is nowhere per-container to put them.
        """
        LOG.debug('Displaying stats of the capsule: %s', capsule.uuid)
        if not hasattr(self.capsule_driver, 'capsule_stats'):
            raise exception.OperationNotSupported(
                message=_('Resource usage is not reported by capsule '
                          'driver %s') % type(self.capsule_driver).__name__)
        return self.capsule_driver.capsule_stats(context, capsule)

    #: The longest a caller may ask two readings to be taken apart. The
    #: RPC worker answering waits that long, so it is kept short.
    MAX_SAMPLE_INTERVAL = 5

    @translate_exception
    def container_sample(self, context, containers, interval=0):
        """Readings of these containers, taken now.

        One reading each without an interval. With one, a second reading
        of every container `interval` seconds after the first: the pair a
        rate is worked out from, for a caller holding no earlier reading
        of its own (docker's one-shot stats). All of them are read
        together, so the wait is `interval` once rather than once per
        container -- docker's own two-sample stats cost a second each.

        Answers {uuid: {'current': reading, 'previous': reading or None}}.
        A container the runtime would not answer about is absent, never
        zeroed.
        """
        interval = max(0, min(int(interval or 0), self.MAX_SAMPLE_INTERVAL))
        if not containers:
            return {}
        first = self.driver.sample_counters(context, containers)
        if not interval:
            return {uuid: {'current': reading, 'previous': None}
                    for uuid, reading in first.items()}
        time.sleep(interval)
        second = self.driver.sample_counters(context, containers)
        return {uuid: {'current': reading, 'previous': first.get(uuid)}
                for uuid, reading in second.items()}

    #: The kinds of object host_sample can read, as a caller names them.
    SAMPLE_TYPES = ('container', 'capsule', 'capsule_container')

    @staticmethod
    def _labelled(obj, label):
        """Whether `obj` carries `label` (`key` or `key=value`)."""
        if not label:
            return True
        key, _, value = label.partition('=')
        labels = obj.labels or {}
        return key in labels and (not value or labels[key] == value)

    @staticmethod
    def _memory_mb(value):
        """A container's memory as whole MiB; its record keeps a string."""
        text = str(value or '').strip().upper().rstrip('B')
        if not text:
            return None
        scale = {'K': 1.0 / 1024, 'M': 1, 'G': 1024, 'T': 1024 * 1024}
        unit = text[-1] if text[-1] in scale else 'M'
        number = text[:-1] if text[-1] in scale else text
        try:
            return int(float(number) * scale[unit])
        except ValueError:
            return None

    def _describe(self, obj, container_type, capsule=None):
        """What a reader needs beside the reading: who, where, how much.

        The allocation is what the record holds -- what was asked for and
        held for it -- not what it used, which is the reading. A capsule's
        allocation is worked out as k8s does (the larger of its containers'
        sum and each init container) so it is not the sum of its children;
        a child says that its allocation is counted in its parent's, so a
        reader adding things up can leave it out.
        """
        entry = {
            'uuid': obj.uuid,
            'container_type': container_type,
            'name': obj.name,
            'project_id': obj.project_id,
            'user_id': obj.user_id,
            'host': self.host,
            'image': obj.image,
            'runtime': obj.runtime,
            'status': obj.status,
            'started_at': (obj.started_at.isoformat()
                           if getattr(obj, 'started_at', None) else None),
            'allocation': {'cpu': obj.cpu,
                           'memory_mb': self._memory_mb(obj.memory),
                           'disk_gb': obj.disk},
            # metering.* only: the convention a caller tags what it wants
            # carried into metering by; everything else stays private.
            'labels': {k: v for k, v in (obj.labels or {}).items()
                       if k.startswith('metering.')},
        }
        if capsule is None:
            entry['allocation_counts'] = notifications.allocation_counts(obj)
        if container_type == 'capsule':
            entry['children'] = [c.uuid for c in
                                 list(obj.containers) +
                                 list(obj.init_containers)]
            entry['allocation_basis'] = (
                'max(sum(containers), max(init_containers)), '
                'sidecars added to whatever runs beside them')
        if capsule is not None:
            entry['capsule_uuid'] = capsule.uuid
            entry['allocation_included_in_parent'] = True
        return entry

    def _sample_kinds(self, context, kinds):
        readings = {}
        if kinds.get('container'):
            readings.update(self.driver.sample_counters(
                context, kinds['container']))
        if kinds.get('capsule'):
            readings.update(self.capsule_driver.sample_capsules(
                context, kinds['capsule']))
        if kinds.get('capsule_container'):
            readings.update(self.capsule_driver.sample_counters(
                context, kinds['capsule_container']))
        return readings

    @translate_exception
    def host_sample(self, context, types=None, label=None, interval=0):
        """A reading of every object of these types on this host.

        For a collector polling the whole host in one call, never on a
        schedule of zun's own. Only the types asked for are read: a caller
        that wants capsules alone does not cost the node a reading of
        every container inside them. `label` narrows it further to what is
        tagged for it (a collector polling a fine interval only for what
        autoscales, for instance).

        Answers {'results': [entry + 'reading' + 'previous'],
        'unavailable': [{'uuid', 'container_type', 'reason'}]}. A container
        or a capsule without a reading (stopped, its sandbox dead) still has
        an allocation, so its row is the whole entry and 'read_at'; each says
        in 'allocation_counts' whether that allocation is to be counted.
        """
        types = [t for t in (types or ('container', 'capsule'))
                 if t in self.SAMPLE_TYPES]
        interval = max(0, min(int(interval or 0), self.MAX_SAMPLE_INTERVAL))
        kinds, described = {}, {}
        if 'container' in types and isinstance(
                self.driver, driver_module.ContainerDriver):
            for c in objects.Container.list_by_host(context, self.host):
                if self._labelled(c, label):
                    kinds.setdefault('container', []).append(c)
                    described[c.uuid] = self._describe(c, 'container')
        if 'capsule' in types or 'capsule_container' in types:
            for cap in objects.Capsule.list_by_host(context, self.host):
                if not self._labelled(cap, label):
                    continue
                if 'capsule' in types:
                    kinds.setdefault('capsule', []).append(cap)
                    described[cap.uuid] = self._describe(cap, 'capsule')
                if 'capsule_container' in types:
                    for child, kind in (
                            [(c, 'capsule_container')
                             for c in cap.containers] +
                            [(c, 'capsule_init_container')
                             for c in cap.init_containers]):
                        kinds.setdefault('capsule_container', []).append(
                            child)
                        described[child.uuid] = self._describe(
                            child, kind, capsule=cap)
        first = self._sample_kinds(context, kinds)
        second = None
        if interval:
            time.sleep(interval)
            second = self._sample_kinds(context, kinds)
        results, unavailable = [], []
        read_at = timeutils.utcnow(with_timezone=True).isoformat()
        for uuid, entry in described.items():
            current = (second if second is not None else first).get(uuid)
            if not current:
                row = {'uuid': uuid,
                       'container_type': entry['container_type'],
                       'reason': 'the runtime gave no reading'}
                if 'allocation_counts' in entry:
                    # It holds as much without a reading as with one, and
                    # a child's is counted in its capsule's.
                    row = dict(entry, read_at=read_at, **row)
                unavailable.append(row)
                continue
            entry['reading'] = current
            entry['previous'] = first.get(uuid) if second is not None else None
            results.append(entry)
        return {'results': results, 'unavailable': unavailable}

    @translate_exception
    def container_sizes(self, context, containers):
        """Each container's writable layer, measured now, by uuid.

        Only when asked: measuring walks the layer on disk.
        """
        if not containers:
            return {}
        sizes = self.driver.measure_writable_layers(context, containers)
        measured_at = timeutils.utcnow(with_timezone=True).isoformat()
        return {uuid: {'size_rw': size, 'measured_at': measured_at}
                for uuid, size in sizes.items()}

    @translate_exception
    def container_stats(self, context, container):
        LOG.debug('Displaying stats of the container: %s', container.uuid)
        try:
            # NOTE(hongbin): capsule shouldn't reach here
            return self.driver.stats(context, container)
        except exception.Conflict:
            # Asked while a stop or start is under way; the caller is told
            # to retry, and a traceback per poll would say nothing more.
            raise
        except exception.DockerError as e:
            LOG.error("Error occurred while calling Docker stats API: %s",
                      str(e))
            raise
        except Exception as e:
            LOG.exception("Unexpected exception: %s", str(e))
            raise

    @translate_exception
    def container_commit(self, context, container, repository, tag=None,
                         options=None):
        LOG.debug('Committing the container: %s', container.uuid)
        options = dict(options or {})
        if _names_a_registry(repository):
            # A repository that names a registry is asking for the image
            # to end up there. Uploading it to an image service this
            # deployment does not read would make an image nobody can
            # run: absent from a listing, unusable by name.
            return self._commit_to_registry(context, container, repository,
                                            tag, options)
        if options:
            # The image-service path uploads a snapshot and carries none
            # of these; refused rather than dropped.
            raise exception.Invalid(_(
                'commit options (%s) are applied only to a commit that '
                'goes to a registry') % ', '.join(sorted(options)))
        snapshot_image = None
        try:
            # NOTE(miaohb): Glance is the only driver that support image
            # uploading in the current version, so we have hard-coded here.
            # https://bugs.launchpad.net/zun/+bug/1697342
            # NOTE(hongbin): capsule shouldn't reach here
            snapshot_image = self.driver.create_image(context, repository,
                                                      glance.GlanceDriver())
        except exception.DockerError as e:
            LOG.error("Error occurred while calling glance "
                      "create_image API: %s",
                      str(e))

        @utils.synchronized(container.uuid)
        def do_container_commit():
            if not self._caught_up(container):
                return
            self._do_container_commit(context, snapshot_image, container,
                                      repository, tag)

        utils.spawn_n(do_container_commit)
        return {"uuid": snapshot_image.id}

    def _commit_to_registry(self, context, container, repository, tag,
                            options=None):
        """Commit, then send it where its name says it belongs.

        Two steps and one of them is slow, so only the first is waited
        for: the commit is local and quick and yields the id a client
        expects back, and the push carries on after. A push that fails
        is logged rather than swallowed -- the image is the thing that
        was asked for, and its absence needs explaining.
        """
        tag = tag or 'latest'
        options = dict(options or {})
        # docker's --pause=false: the writable layer is read while the
        # container keeps running. The pause is this service's own step,
        # so it is this service that skips it.
        pause = options.pop('pause', True)
        unpause = False
        settle = getattr(self.driver, 'settle_for_commit', None)
        if settle is not None and container.status == consts.RUNNING:
            # While it can still be asked: a paused container runs
            # nothing.
            settle(context, container)
        if pause and container.status == consts.RUNNING:
            container = self.driver.pause(context, container)
            container.save(context)
            unpause = True
        try:
            if options or not pause:
                committed = self.driver.commit(context, container,
                                               repository, tag, pause=pause,
                                               **options)
            else:
                committed = self.driver.commit(context, container,
                                               repository, tag)
        finally:
            if unpause:
                try:
                    container = self.driver.unpause(context, container)
                    container.save(context)
                except Exception as exc:                    # noqa: BLE001
                    LOG.exception('Unexpected exception: %s', str(exc))

        registry = _credential_for(context, repository, container)

        def push():
            try:
                self.driver.push_image(
                    context, repository, tag, registry,
                    img_driver.load_image_driver('docker'))
                LOG.info('pushed %s:%s, committed from %s', repository, tag,
                         container.uuid)
            except Exception as exc:                        # noqa: BLE001
                LOG.error('could not push %s:%s, committed from %s: %s',
                          repository, tag, container.uuid, exc)

        utils.spawn_n(push)
        return {'uuid': _image_id_of(committed)}

    def _do_container_image_upload(self, context, snapshot_image,
                                   container_image_id, data, tag):
        try:
            # NOTE(hongbin): capsule shouldn't reach here
            self.driver.upload_image_data(context, snapshot_image,
                                          tag, data, glance.GlanceDriver())
        except Exception as e:
            LOG.exception("Unexpected exception while uploading image: %s",
                          str(e))
            # NOTE(hongbin): capsule shouldn't reach here
            self.driver.delete_committed_image(context, snapshot_image.id,
                                               glance.GlanceDriver())
            self.driver.delete_image(context, container_image_id,
                                     'docker')
            raise

    @wrap_container_event(prefix='compute',
                          finish_action=container_actions.COMMIT)
    def _do_container_commit(self, context, snapshot_image, container,
                             repository, tag=None):
        container_image_id = None
        LOG.debug('Creating image...')
        if tag is None:
            tag = 'latest'

        # ensure the container is paused before doing commit
        unpause = False
        if container.status == consts.RUNNING:
            # NOTE(hongbin): capsule shouldn't reach here
            container = self.driver.pause(context, container)
            container.save(context)
            unpause = True

        try:
            # NOTE(hongbin): capsule shouldn't reach here
            container_image_id = self.driver.commit(context, container,
                                                    repository, tag)
            container_image = self.driver.get_image(repository + ':' + tag)
        except exception.DockerError as e:
            LOG.error("Error occurred while calling docker commit API: %s",
                      str(e))
            # NOTE(hongbin): capsule shouldn't reach here
            self.driver.delete_committed_image(context, snapshot_image.id,
                                               glance.GlanceDriver())
            raise
        finally:
            if unpause:
                try:
                    # NOTE(hongbin): capsule shouldn't reach here
                    container = self.driver.unpause(context, container)
                    container.save(context)
                except Exception as e:
                    LOG.exception("Unexpected exception: %s", str(e))

        LOG.debug('Upload image %s to glance', container_image_id)
        self._do_container_image_upload(context, snapshot_image,
                                        container_image_id,
                                        container_image, tag)

    def image_delete(self, context, image):
        utils.spawn_n(self._do_image_delete, context, image)

    def _do_image_delete(self, context, image):
        LOG.debug('Deleting image...')
        # TODO(hongbin): Let caller pass down image_driver instead of using
        # CONF.default_image_driver
        if image.image_id:
            self.driver.delete_image(context, image.image_id)
        image.destroy(context, image.uuid)

    def image_pull(self, context, image):
        utils.spawn_n(self._do_image_pull, context, image)

    def _do_image_pull(self, context, image):
        LOG.debug('Creating image...')
        image_driver_name = CONF.default_image_driver
        repo_tag = utils.image_reference(image.repo, image.tag)
        if uuidutils.is_uuid_like(image.repo):
            image.tag = ''
            image_driver_name = 'glance'
        try:
            with image_guard.pulling(self.driver, image.project_id or '',
                                     repo_tag):
                pulled_image, image_loaded = self.driver.pull_image(
                    context, image.repo, image.tag,
                    driver_name=image_driver_name)
            if not image_loaded:
                self.driver.load_image(pulled_image['path'])

            if pulled_image['driver'] == 'glance':
                self.driver.read_tar_image(pulled_image)
                if pulled_image['tag'] not in pulled_image['tags']:
                    LOG.warning("The glance image tag %(glance_tag)s is "
                                "different from %(tar_tag)s the tag in tar",
                                {'glance_tag': pulled_image['tags'],
                                 'tar_tag': pulled_image['tag']})
                repo_tag = utils.image_reference(pulled_image['repo'],
                                                 pulled_image['tag'])
            image_dict = self.driver.inspect_image(repo_tag)

            # An image pulled by digest alone has no tags, and the
            # digest it was asked for is already the most exact name.
            if image_dict.get('RepoTags'):
                image_parts = image_dict['RepoTags'][0].split(":", 1)
                image.repo = image_parts[0]
                image.tag = image_parts[1]
            image.image_id = image_dict['Id']
            image.size = image_dict['Size']
            image.save()
        except exception.ImageNotFound as e:
            LOG.error(str(e))
            return
        except exception.DockerError as e:
            LOG.error("Error occurred while calling Docker image API: %s",
                      str(e))
            raise
        except Exception as e:
            LOG.exception("Unexpected exception: %s",
                          str(e))
            raise

    @translate_exception
    def image_search(self, context, image, image_driver_name, exact_match,
                     registry):
        LOG.debug('Searching image...', image=image)
        repo, tag = utils.parse_image_name(image, image_driver_name,
                                           registry=registry)
        try:
            return self.driver.search_image(context, repo, tag,
                                            image_driver_name, exact_match)
        except Exception as e:
            LOG.exception("Unexpected exception while searching image: %s",
                          str(e))
            raise

    @periodic_task.periodic_task(run_immediately=True)
    def inventory_host(self, context):
        rt = self._get_resource_tracker()
        rt.update_available_resources(context)
        try:
            # Also here: a host that could not be told, or was changed
            # in the database, reports it within one look.
            rt.report_scheduling(context)
        except Exception as e:
            LOG.warning('Could not report whether this host is scheduled '
                        'to; tried again at the next look: %s', e)
        if not self._identity_kept:
            # The very first start made the record just now.
            try:
                self._identity_kept = identity.remember(context, self.host)
            except Exception as e:
                LOG.warning('Could not keep which compute node this '
                            'machine is: %s', e)

    def scheduling_changed(self, context):
        """Report now whether this host is scheduled to.

        It was enabled or disabled. The scheduler asks placement first,
        and what placement has is what this host last wrote there: left
        to its next look, a host just enabled is not chosen for up to a
        minute, and one just disabled may still be.
        """
        self._get_resource_tracker().report_scheduling(context)

    def _get_cpuset_limits(self, compute_node, container):
        for numa_node in compute_node.numa_topology.nodes:
            if len(numa_node.cpuset) - len(
                    numa_node.pinned_cpus) >= container.cpu and \
                    numa_node.mem_available >= container.memory:
                return {
                    'node': numa_node.id,
                    'cpuset_cpu': numa_node.cpuset,
                    'cpuset_cpu_pinned': numa_node.pinned_cpus,
                    'cpuset_mem': numa_node.mem_available
                }
        msg = _("There may be not enough numa resources.")
        raise exception.NoValidHost(reason=msg)

    def _get_resource_tracker(self):
        # Locked: at start-up the inventory periodic task, the operations
        # init_containers resumes and the first RPC calls all get here at
        # once, and on native threads building the tracker is no longer
        # atomic. Two trackers would leave the one kept without the
        # compute node the other one found.
        if not self._resource_tracker:
            with self._resource_tracker_lock:
                if not self._resource_tracker:
                    self._resource_tracker = (
                        compute_node_tracker.ComputeNodeTracker(
                            self.host, self.driver, self.capsule_driver,
                            self.reportclient))
        return self._resource_tracker

    #: How long a container is remembered as having had its volumes
    #: released. Longer than its record can last: the task below removes
    #: that within a minute or two.
    _VOLUMES_RELEASED_FOR = 600

    def release_volumes_of_removed(self, context, container):
        """Give back the volumes of a container its runtime has removed.

        A container made to be removed when it exits (`--rm`) is removed by
        the runtime itself. Its record is marked DELETED by whoever notices
        first, a show or the state sync, and stays until the task below
        deletes it -- and its volumes stayed attached with it, to a
        container that no longer existed, for up to two minutes. The next
        `run --rm` with the same volume was refused all that time.

        Only the volumes go here, and its ports (see below), and at once.
        The record is left for the task below as before, because it is
        what a caller still waiting on the container reads its exit code
        and its last word from.
        """
        if not (getattr(container, 'auto_remove', False) and
                container.status == consts.DELETED and
                isinstance(container, objects.Container)):
            return
        now = time.monotonic()
        for uuid, since in list(self._volumes_released.items()):
            if now - since > self._VOLUMES_RELEASED_FOR:
                del self._volumes_released[uuid]
        if container.uuid in self._volumes_released:
            # Every show of it until the record goes comes through here.
            return
        self._volumes_released[container.uuid] = now
        self._collect_removed_soon()
        # A copy: the one given is on its way back to whoever asked for
        # the show, and catching up writes to what it is handed.
        container = container.obj_clone()

        @utils.synchronized(container.uuid)
        def do_release():
            if not self._caught_up(container):
                return
            if (container.task_state is not None or
                    container.status != consts.DELETED):
                # Being deleted meanwhile: that detaches them.
                return
            LOG.info('Releasing the volumes of container %s, which its '
                     'runtime has removed', container.uuid)
            try:
                self._detach_volumes(context, container, reraise=False)
            except Exception:
                # The delete that follows detaches what is left.
                LOG.exception('Could not release the volumes of %s',
                              container.uuid)
            self._release_ports_of_removed(context, container)

        utils.spawn_n(do_release)

    def _release_ports_of_removed(self, context, container):
        """Give back the ports of a container its runtime has removed.

        With its volumes and for the same reason: the record stays for
        whoever reads what the container returned, and what it held need
        not stay with it. A port that stays goes on answering to its
        names: where a name is held by several ports (Neutron's DNS
        records of same-name ports, a service of several replicas), the
        address of a container that is gone was resolved among those of
        the ones still there, for up to 80 seconds.

        The delete that follows releases them again and finds them gone,
        which it takes; one that could not be released here is its to
        release.
        """
        every, ours = set(), set()
        for addresses in (container.addresses or {}).values():
            for address in addresses:
                every.add(address['port'])
                if not address.get('preserve_on_delete'):
                    ours.add(address['port'])
        if not every:
            return
        try:
            neutron.NeutronAPI(context).delete_or_unbind_ports(every, ours)
        except Exception:
            LOG.exception('Could not release the ports of %s',
                          container.uuid)

    #: Seconds the record of a container its runtime removed is kept from
    #: when it was last written, for whoever waits on the container to
    #: read what it returned: they ask every few seconds, and what it
    #: returned is written a moment after the mark.
    _REMOVED_KEPT_FOR = 20

    @classmethod
    def _lately_written(cls, container):
        written = container.updated_at or container.created_at
        if written is None:
            return False
        if written.tzinfo is not None:
            written = timeutils.normalize_time(written)
        return not timeutils.is_older_than(written, cls._REMOVED_KEPT_FOR)

    def _collect_removed_soon(self):
        """Delete the records just marked, once they have been kept.

        They count against the quota until they go, and the task below comes
        by once a minute only: twenty seconds became up to eighty. Run more
        often it would ask the database on every node all day long; this
        asks when there is something. However many are marked meanwhile,
        one thread waits.
        """
        with self._collecting_lock:
            if self._collecting:
                return
            self._collecting = True
        utils.spawn_worker(self._collect_removed)

    def _collect_removed(self):
        left = False
        try:
            time.sleep(self._REMOVED_KEPT_FOR + 3)
        finally:
            # Before looking: one marked from here on may be missed.
            with self._collecting_lock:
                self._collecting = False
        try:
            left = self.delete_unused_containers(
                context.get_admin_context(all_projects=True))
        except Exception:
            # The task below comes by all the same.
            LOG.exception('Could not delete the records of removed '
                          'containers')
        if left:
            self._collect_removed_soon()

    @periodic_task.periodic_task(run_immediately=True)
    def delete_unused_containers(self, context):
        """Delete container with status DELETED

        Returns whether any was left for later, as marked too lately.
        """
        # NOTE(kiennt): Need to filter with both status (DELETED) and
        #               task_state (None). If task_state in
        #               [CONTAINER_DELETING] it may
        #               raise some errors when try to delete container.
        filters = {
            'auto_remove': True,
            'status': consts.DELETED,
            'task_state': None,
            # This node's only: every compute node runs this task, and an
            # unfiltered list has each of them trying to delete containers that
            # live somewhere else.
            'host': self.host,
        }
        containers = objects.Container.list(context, filters=filters)

        left = False
        if containers:
            for container in containers:
                if self._lately_written(container):
                    # Its turn is the next one: taken the moment it was
                    # marked, `docker run --rm` of a command that failed
                    # was answered 0, the record gone before it was read.
                    left = True
                    continue
                try:
                    msg = ('%(behavior)s deleting container '
                           '%(container_name)s with status DELETED')
                    LOG.info(msg, {'behavior': 'Start',
                                   'container_name': container.name})
                    self.container_delete(context, container, True)
                    LOG.info(msg, {'behavior': 'Complete',
                                   'container_name': container.name})
                except Exception:
                    return left
        return left

    @periodic_task.periodic_task(spacing=CONF.probe_check_interval,
                                 run_immediately=True)
    @context.set_context
    def check_container_probes(self, ctx):
        """Run probes that are due.

        On its own clock rather than the state sync's: a probe has the period
        its author asked for, and sharing the sync interval made every probe
        run at that interval however short a period was declared.
        """
        # A container of its own has docker's healthcheck instead of
        # probes, and a runtime that does not run it leaves it to the
        # driver.
        checks = getattr(self.driver, 'check_healthchecks', None)
        ended = getattr(self.driver, 'remove_the_ended', None)
        if checks is not None or ended is not None:
            try:
                mine = objects.Container.list_by_host(ctx, self.host)
                if ended is not None:
                    # `--rm`, which such a runtime does not do either.
                    ended(ctx, mine, self)
                if checks is not None:
                    checks(ctx, mine)
            except Exception as e:
                LOG.warning('Could not look after the containers of this '
                            'host: %s', e)
        if not hasattr(self.capsule_driver, 'check_probes'):
            return
        # Only this node's capsules. Every compute node runs this task, and an
        # unfiltered list has each of them probing every capsule in the
        # deployment — the ones they do not host have no container to exec
        # into, so those probes fail and overwrite the result of the node that
        # actually ran them.
        self.capsule_driver.check_probes(
            ctx, objects.Capsule.list_by_host(ctx, self.host))

    @periodic_task.periodic_task(spacing=120)
    @context.set_context
    def delete_for_hosts_that_are_off(self, ctx):
        """Carry out the deletes a host that is off was left with."""
        try:
            ctx = ctx.elevated()
            # A client of its own, made with this context: it sends the
            # one it was made with.
            told = type('Told', (), {})()
            told.rpcapi = compute_rpcapi.API(context=ctx)
            move.Mover(told).delete_what_was_to_be(ctx)
        except Exception:
            LOG.exception('Could not look for what hosts that are off '
                          'were to delete; looked for again later')

    @periodic_task.periodic_task(
        spacing=CONF.compute.reclaim_orphan_ports_interval)
    @context.set_context
    def reclaim_orphan_ports(self, ctx):
        """Delete Neutron ports whose container no longer exists.

        A port is created for a container and deleted with it. When the delete
        path fails before it gets that far -- and for five days it did, waiting
        on a shim that was gone -- the port outlives everything that knows
        about it: the container row is hard-deleted, so nothing is left that
        could ever connect the two again. Measured here: 136 such ports on one
        tenant, against 8 running pods, on a /24 where 152 of 253 addresses
        were spoken for. The wall this ends at is "no address available", and
        nothing at that point points back at a capsule deleted last week.

        ⚠️ Only ports whose real owner is something outside Zun -- today a
        Kubernetes pod, marked at creation by network/neutron.py. A capsule or
        container a tenant made through the Zun API is theirs: its port may be
        one they mean to keep, and this has no way to know. Zun's own leak is
        not a licence to tidy somebody else's project.
        """
        if not CONF.compute.reclaim_orphan_ports:
            return

        # ⚠️ The context the decorator handed in, not a fresh admin one.
        # set_context builds it with all_projects=True; get_admin_context()
        # defaults to False, and a container list missing every other tenant's
        # rows would make their ports look orphaned and delete them.
        neutron_api = neutron.NeutronAPI(ctx)
        try:
            ports = neutron_api.list_ports(
                device_owner=consts.DEVICE_OWNER_ZUN,
                **{consts.BINDING_HOST_ID: self.host})['ports']
        except Exception as e:
            LOG.warning('Orphan port sweep skipped: %s', str(e))
            return

        # Every container this deployment knows of, not just this host's: a
        # port bound here can belong to a container the database has moved,
        # and deleting it because this node has not heard of it would take the
        # network from a container that is running somewhere else.
        # ⚠️ Capsules too: Container.list answers only TYPE_CONTAINER rows,
        # and a capsule's port carries the capsule's uuid. Listed alone, every
        # capsule whose sandbox is down for the moment -- being rebuilt, say
        # -- would have its port taken for an orphan's.
        known = {c.uuid for c in objects.Container.list(ctx)}
        known.update(c.uuid for c in objects.Capsule.list(ctx))

        now = timeutils.utcnow()
        for port in ports:
            if not (port.get('description') or '').startswith(
                    neutron.PORT_OWNER_PREFIX):
                continue
            if port.get('device_id') in known:
                continue
            if port.get('status') != 'DOWN':
                # Still carrying traffic. Whatever the database thinks, that
                # is not an orphan.
                continue
            created = port.get('created_at')
            if created:
                try:
                    age = now - timeutils.parse_isotime(created).replace(
                        tzinfo=None)
                except (ValueError, TypeError):
                    continue
                if age.total_seconds() < CONF.compute.reclaim_orphan_ports_grace:
                    # A port made moments ago belongs to a container being
                    # created right now, whose row this may simply not have
                    # read yet.
                    continue
            LOG.info('Deleting orphan port %(port)s: it was made for '
                     '%(owner)s and its container %(device)s is gone',
                     {'port': port['id'], 'owner': port['description'],
                      'device': port.get('device_id')})
            try:
                neutron_api.delete_port(port['id'])
            except Exception as e:
                LOG.warning('Could not delete orphan port %(port)s: %(err)s',
                            {'port': port['id'], 'err': str(e)})

    @periodic_task.periodic_task(
        spacing=CONF.compute.reclaim_node_resources_interval)
    @context.set_context
    def reclaim_storage_ports(self, ctx):
        """Delete storage ports of capsules that are gone, and give back the
        storage subnets of projects that are.

        Not a matter of tidiness, and so not for reclaim_orphan_ports to
        switch off: a subnet is granted its project's shares, and goes back
        to the pool only once those grants are withdrawn.
        """
        try:
            storage_network.reclaim(
                lambda: {c.uuid for c in objects.Capsule.list(ctx)})
        except Exception as e:
            LOG.warning('Storage port sweep skipped: %s', str(e))

    @periodic_task.periodic_task(
        spacing=CONF.volume.storage_tls_renew_interval)
    @context.set_context
    def renew_storage_certificates(self, ctx):
        """Give the VMs here new client certificates for their network
        storage before the ones they have run out.

        ⚠️ A failure is an error, not a warning, and is said every time
        until it is mended: a VM whose certificate ran out loses its mounts
        the next time its connection is made anew, and for good.

        ⚠️ The driver of capsules is the one to ask: where containers are
        docker's, theirs knows nothing of this, and asked instead of the
        other it had every look end here without a word.
        """
        renew = getattr(self.capsule_driver, 'renew_share_certificate', None)
        if renew is None or not storage_tls.enabled():
            return
        try:
            capsules = objects.Capsule.list_by_host(ctx, self.host)
        except Exception as e:
            LOG.error('Storage certificates not looked at: %s', str(e))
            return
        left = []
        failed = 0
        for capsule in capsules:
            if not capsule.container_id:
                continue
            try:
                left.append(renew(capsule))
            except Exception as e:
                failed += 1
                LOG.error('%s', str(e))
        left = [one for one in left if one is not None]
        # One line a look, for whoever watches: the errors above say which
        # and why, this says how long there is. ⚠️ Said with nothing to
        # say as well: that the line is there is how a node that looks is
        # told from one that does not.
        LOG.info('Storage certificates: %(good)d good, the first runs '
                 'out in %(days)s days; %(failed)d not renewed',
                 {'good': len(left), 'failed': failed,
                  'days': min(left).days if left else '-'})

    @periodic_task.periodic_task(
        spacing=CONF.compute.reclaim_orphan_containers_interval)
    @context.set_context
    def reclaim_orphan_containers(self, ctx):
        """Reap runtime objects nothing claims, on whichever driver runs here.

        The third of the sweeps, and the one closest to the metal: ports and
        node resources outlive their container, this outlives the record that
        the container ever existed. The mechanics are shared
        (zun/container/orphan.py); what each driver supplies is its own
        authority -- dockerd on one path, the owner label and its rows on the
        other -- because only that differs.
        """
        self._reap_what_is_not_held_here(ctx)

    def _reap_what_is_not_held_here(self, ctx, at_start=False):
        """One round of the sweep; at start, with no minimum age.

        Never raises. At start a round that failed leaves what it would
        have removed, loudly, and the periodic rounds come back to it:
        a host kept from starting by one sandbox that will not go would
        leave everything else it holds unattended.
        """
        mode = CONF.compute.reclaim_orphan_containers
        if mode == 'off':
            return
        try:
            # Before the round, not after: one moved while it runs was not
            # looked for by it.
            moved = dbapi.moves_left_on(ctx, self.host)
        except Exception as e:
            LOG.warning('Could not read what was moved from this host: %s',
                        e)
            return
        clean = not CONF.compute.reclaim_orphan_containers_dry_run

        drivers = [self.driver]
        if self.capsule_driver is not self.driver:
            drivers.append(self.capsule_driver)

        min_age = (0 if at_start
                   else CONF.compute.reclaim_orphan_containers_min_age)
        log = LOG.error if at_start else LOG.warning
        for drv in drivers:
            if mode == 'docker_only' and type(drv).__name__ != 'DockerDriver':
                # Not looked at is not found clean.
                clean = False
                continue
            try:
                _reaped, _young, failed = drv.reap_orphans(
                    ctx, min_age,
                    dry_run=CONF.compute.reclaim_orphan_containers_dry_run)
                if failed and at_start:
                    log('%(n)s runtime object(s) on %(drv)s that are not '
                        'this host\'s could not be removed at start; the '
                        'periodic sweep will try again',
                        {'n': failed, 'drv': type(drv).__name__})
                if failed:
                    clean = False
            except Exception as e:
                clean = False
                log('Orphan container sweep failed on %(drv)s: %(err)s',
                    {'drv': type(drv).__name__, 'err': e})
        # After the sandboxes, which are what holds a device open, and
        # only when all of them went.
        if clean and self._moved_volumes_are_let_go(ctx, moved):
            self._say_clean(ctx, moved)

    def _moved_volumes_are_let_go(self, ctx, moved):
        """Disconnect here the volumes that were moved from this host.

        A move lets them go in Cinder and leaves the host alone: a host
        without power has nothing connected. One that was only thought to
        be off is back with every device still there, a client of the
        backend that keeps the volume from being deleted. False while one
        is left or could not be looked for, and the host is not clean.
        """
        try:
            left = left_behind.let_go(ctx, self.host,
                                      dbapi.volumes_of_moves(ctx, moved))
        except Exception as e:
            LOG.warning('Could not let go of the volumes moved from this '
                        'host: %s', e)
            return False
        return not left

    def _say_clean(self, ctx, moved):
        """Tell who waits to let this host back that it holds only its own.

        Said after every round that removed all it found, by every driver
        here, for real. A round that left something, could not ask the
        records, was a rehearsal or was switched off says nothing, and the
        host stays as its start left it: not known to be clean.
        """
        try:
            dbapi.moves_cleaned(ctx, moved)
            dbapi.update_zun_service(self.host, 'zun-compute',
                                     {'cleaned': True})
        except Exception as e:
            LOG.warning('Could not record that this host is clean: %s', e)

    def _keep_record(self, what, obj):
        """Write down, for a collector on the node, what was just saved.

        Told by the object model of every save and removal made in this
        process, so the file follows the row whichever operation wrote it.
        Never raises: a file is a copy, and the comparison with the
        database puts right what is missed here.
        """
        if self._records is None:
            return
        try:
            kind = notifications._kind(obj)
            if kind not in ('container', 'capsule'):
                # A capsule's container has no record of its own, but
                # whether the capsule holds anything goes by it.
                if what != 'saved':
                    return
                obj = notifications._capsule_of(
                    getattr(obj, '_context', None), obj)
                if obj is None:
                    return
                kind = 'capsule'
            if what == 'removing' or obj.host != self.host:
                self._records.remove(obj.uuid)
            else:
                self._records.write(
                    self._describe(self._as_stored(obj, kind), kind))
        except Exception as exc:                            # noqa: BLE001
            LOG.warning('The record of %(uuid)s for metering was not '
                        'kept: %(why)s',
                        {'uuid': getattr(obj, 'uuid', None), 'why': exc})

    @staticmethod
    def _as_stored(obj, kind):
        """`obj` as the database holds it, where that is not what it has.

        A start is saved to the microsecond and kept to the second. The
        API reads the row, so the record has to say what the row says:
        a collector reading both would change the resource back and
        forth until the next comparison.
        """
        if not getattr(getattr(obj, 'started_at', None), 'microsecond', 0):
            return obj
        cls = objects.Capsule if kind == 'capsule' else objects.Container
        return cls.get_by_uuid(
            context.get_admin_context(all_projects=True), obj.uuid)

    def _settle_records(self, ctx):
        """Make the records what the database says this node holds.

        For what was written to the database by another process, and what
        this one missed. Nothing is dropped unless all of it was read.
        """
        if self._records is None:
            return
        began = self._records.begin()
        try:
            entries = [self._describe(c, 'container')
                       for c in objects.Container.list_by_host(
                           ctx, self.host)]
            entries += [self._describe(c, 'capsule')
                        for c in objects.Capsule.list_by_host(
                            ctx, self.host)]
        except Exception as exc:                            # noqa: BLE001
            LOG.warning('The records for metering were not compared with '
                        'the database: %s', exc)
            return
        self._records.settle(began, entries, CONF.metering.record_interval)

    @periodic_task.periodic_task(spacing=_REPORT_TICK, run_immediately=True)
    @context.set_context
    def settle_metering_records(self, ctx):
        """The interval is checked here, for the reason at the top."""
        if self._records is None:
            return
        if self._due('metering_records', CONF.metering.record_interval):
            self._settle_records(ctx)

    @periodic_task.periodic_task(spacing=_REPORT_TICK, run_immediately=False)
    @context.set_context
    def rotate_container_logs(self, ctx):
        """Keep a running container's log from growing without bound.

        The interval is checked here rather than given to the decorator, for
        the reason at the top of this class.
        """
        rotate = getattr(self.capsule_driver, 'rotate_logs', None)
        if rotate is None:
            return
        if not self._due('log_rotation', CONF.cri_log_rotate_interval):
            return
        try:
            rotate()
        except Exception as e:
            LOG.warning('Log rotation skipped: %s', str(e))

    @periodic_task.periodic_task(spacing=60)
    @context.set_context
    def reclaim_stale_networks(self, ctx):
        """Remove this node's network wrappers that nothing removes.

        See the docker driver: the wrapper made for a neutron network is
        removed when the last container on it leaves this node, and only
        then. A delete that failed part way, or a neutron network removed
        while the wrapper sat empty, leaves it behind holding the address
        pool kuryr made for it. The interval is checked here rather than
        given to the decorator, for the reason at the top of this class.
        """
        if not CONF.compute.reclaim_stale_networks:
            return
        if not self._due('stale_networks',
                         CONF.compute.reclaim_stale_networks_interval):
            return
        try:
            self.driver.reclaim_stale_networks(ctx)
        except Exception as e:
            LOG.warning('Stale network sweep skipped: %s', str(e))

    @periodic_task.periodic_task(
        spacing=CONF.compute.reclaim_node_resources_interval)
    @context.set_context
    def reclaim_orphan_node_resources(self, ctx):
        """Release node resources whose volume mapping is gone.

        A filesystem volume can leave a mount behind if the service dies after
        deleting its mapping. Once the row is gone, nothing in the normal
        detach path will look for that mount again.

        Only paths under this service's own volume directory are touched, and
        only when no mapping claims them. Kernel block-device inventories are
        deliberately excluded: on a host shared with Nova, an RBD image name
        does not prove that Zun owns the mapping.
        """
        try:
            volume_dir = CONF.volume.volume_dir
            mappings = objects.VolumeMapping.list(ctx)
            live = {m.volume.uuid for m in mappings}
        except Exception as e:
            # An unreadable database reads as "nothing is live", which would
            # unmount every volume this node is serving.
            LOG.warning('Orphan resource sweep skipped: could not list volume '
                        'mappings: %s', str(e))
            return

        self._reclaim_orphan_mounts(volume_dir, live)

    @periodic_task.periodic_task(
        spacing=CONF.compute.reclaim_node_resources_interval)
    @context.set_context
    def let_go_of_volumes_left(self, ctx):
        """Disconnect what a delete could not, now that it may be free.

        A forced delete, and the release of one its runtime removed, go
        on past a disconnect that failed: the device was open still, in
        a virtual machine that was slow to let its disk go. The record
        stays (see _detach_volume), and is tried here until the volume
        is let go -- by nobody's hand. Only what this host attached and
        only of containers that have no record left: one that has is
        its own delete's to detach.
        """
        try:
            left = objects.VolumeMapping.list_left_on(ctx, self.host)
        except Exception as e:
            LOG.warning('Could not look for volumes left connected: %s', e)
            return
        for volmap in left:
            try:
                self._let_go_of_one_left(ctx.elevated(), volmap)
            except Exception as e:
                LOG.warning('Volume %(volume)s, of container %(container)s '
                            'which is gone, is still connected here and '
                            'is tried again: %(err)s',
                            {'volume': volmap.cinder_volume_id,
                             'container': volmap.container_uuid, 'err': e})

    def _let_go_of_one_left(self, ctx, volmap):
        # Read before the record goes: they are read off it.
        said = {'volume': volmap.cinder_volume_id,
                'container': volmap.container_uuid}
        last = objects.VolumeMapping.count(
            ctx, volume_id=volmap.volume_id) == 1
        made_for_it = bool(volmap.auto_remove)
        drivers = [self.driver]
        if self.capsule_driver is not self.driver:
            drivers.append(self.capsule_driver)
        driver = drivers[0]
        if last:
            for n, driver in enumerate(drivers):
                try:
                    driver.detach_volume(ctx, volmap)
                    break
                except exception.VolumeNotPrepared:
                    # Not a kind this driver attaches: the other's.
                    if n == len(drivers) - 1:
                        raise
        volmap.destroy()
        LOG.info('Let go of volume %(volume)s, left connected by container '
                 '%(container)s which is gone', said)
        if last and made_for_it:
            # Made for the container and to go with it, as its delete
            # would have had it: or it is left in the tenant's project,
            # a volume of theirs that they never asked to keep.
            driver.delete_volume(ctx, volmap)

    @periodic_task.periodic_task(
        spacing=CONF.compute.reclaim_node_resources_interval)
    @context.set_context
    def reclaim_orphan_node_files(self, ctx):
        """Remove lock, log and hosts files of containers that are gone.

        ⚠️ Only what two sweeps in a row found unclaimed. The CNI daemon takes a
        container's lock once more after the record has gone (see
        _on_container_deleted), and a file unlinked under it would let the next
        holder in beside it; the time between two sweeps is well past that.
        """
        try:
            claimed = self._uuids_on_this_host(ctx)
        except Exception as e:
            # Unreadable reads as "nothing is claimed", which would remove the
            # logs of every container on this node.
            LOG.warning('Orphan file sweep skipped: could not list containers:'
                        ' %s', str(e))
            return

        found = set()
        for root, pattern in (
                (lockutils.get_lock_path(CONF), node_files.LOCK),
                (CONF.cri_log_root, node_files.LOG_FILE),
                (CONF.cri_hosts_root, node_files.HOSTS_FILE)):
            if root:
                found |= node_files.unclaimed(root, pattern, claimed,
                                              ORPHAN_FILE_MIN_AGE)
        second_look = found & self._unclaimed_files
        self._unclaimed_files = found - second_look
        removed = node_files.remove(second_look)
        if removed:
            LOG.info('Removed %d files of containers that no longer exist',
                     removed)

    @staticmethod
    def _uuids_on_this_host_of(capsules, containers):
        claimed = {c.uuid for c in containers}
        for capsule in capsules:
            claimed.add(capsule.uuid)
            claimed.update(m.uuid for m in capsule.containers or [])
            claimed.update(m.uuid for m in capsule.init_containers or [])
        return claimed

    def _uuids_on_this_host(self, ctx):
        return self._uuids_on_this_host_of(
            objects.Capsule.list_by_host(ctx, self.host),
            objects.Container.list_by_host(ctx, self.host))

    def _reclaim_orphan_mounts(self, volume_dir, live):
        try:
            with open('/proc/mounts') as f:
                mounted = [line.split()[1] for line in f
                           if len(line.split()) > 1]
        except OSError as e:
            LOG.warning('Orphan mount sweep skipped: %s', str(e))
            return

        for path in mounted:
            if os.path.dirname(path) != volume_dir.rstrip('/'):
                continue
            if os.path.basename(path) in live:
                continue
            LOG.info('Unmounting %s: no volume mapping claims it', path)
            try:
                utils.execute('umount', path, run_as_root=True)
                if os.path.isdir(path):
                    os.rmdir(path)
            except Exception as e:
                LOG.warning('Could not unmount %(path)s: %(err)s',
                            {'path': path, 'err': e})

    @periodic_task.periodic_task(
        spacing=CONF.compute.reclaim_allocations_interval)
    @context.set_context
    def reclaim_stale_allocations(self, ctx):
        """Give back placement allocations whose consumer no longer exists.

        A claim is written to placement before a container is built, and the
        create path gives it back on failure -- but only if this service is
        alive to do it. Killed at the wrong moment, or failing in a way an
        earlier release of this code did not catch, the allocation stays,
        keyed by a container uuid nothing will ever ask about again. Enough of
        them and the node reports full and is scheduled nothing, while running
        almost nothing.

        Fails closed in every uncertain direction: it acts only on this node's
        own resource provider, only on consumers absent from the database, and
        it skips the whole sweep if the database cannot answer -- deleting on
        an unreadable database would take live containers' resources away from
        them.

        On a host shared with nova the provider carries nova's allocations
        too, absent from this database just as a leaked one is. There only a
        consumer placement says is ours is touched: anything written before
        claims were marked, or that it cannot say about, is left alone, since
        taking an instance's allocation is far worse than leaving a leak.

        ⚠️ Only what two sweeps in a row found. The API claims first and writes
        the host on the record after, so a capsule being scheduled has an
        allocation here and is not yet on this node's list. Taking it would
        leave a running capsule holding nothing.
        """
        shared = CONF.compute.host_shared_with_nova
        rt = self._get_resource_tracker()
        rp_uuid = getattr(rt, 'rp_uuid', None)
        if not rp_uuid:
            return

        try:
            allocations = self.reportclient.\
                get_allocations_for_resource_provider(ctx, rp_uuid).allocations
        except Exception as e:
            LOG.warning("Allocation reclaim skipped: could not read "
                        "placement: %s", str(e))
            return
        if not allocations:
            return

        try:
            live = set()
            for c in objects.Container.list_by_host(ctx, self.host):
                live.add(c.uuid)
            for c in objects.Capsule.list_by_host(ctx, self.host):
                live.add(c.uuid)
                for inner in (c.containers or []):
                    live.add(inner.uuid)
        except Exception as e:
            # An unreadable database reads as "every consumer is stale", which
            # would delete the allocations of everything actually running.
            LOG.warning("Allocation reclaim skipped: could not list this "
                        "node's containers: %s", str(e))
            return

        stale = {consumer for consumer in allocations
                 if consumer not in live and
                 (not shared or self._is_our_consumer(ctx, consumer))}
        second_look = stale & self._stale_allocations
        # A release that fails below is found again by the next sweep.
        self._stale_allocations = stale
        for consumer in second_look:
            LOG.info("Reclaiming placement allocation of %s: no such "
                     "container on this node", consumer)
            try:
                self.reportclient.delete_allocation_for_container(
                    ctx, consumer)
            except Exception as e:
                LOG.warning("Could not reclaim allocation %s: %s",
                            consumer, str(e))

    def _is_our_consumer(self, ctx, consumer):
        try:
            return (self.reportclient.get_consumer_type(ctx, consumer) ==
                    report.ZUN_CONSUMER_TYPE)
        except Exception as e:
            LOG.warning("Allocation %s left alone: could not read whose it "
                        "is: %s", consumer, str(e))
            return False

    @periodic_task.periodic_task(spacing=CONF.sync_container_state_interval,
                                 run_immediately=True)
    @context.set_context
    def sync_container_state(self, ctx):
        LOG.debug('Start syncing container states.')

        capsules = objects.Capsule.list_by_host(ctx, self.host)
        if isinstance(self.driver, driver_module.ContainerDriver):
            containers = objects.Container.list_by_host(ctx, self.host)
            self.driver.update_containers_states(ctx, containers, self)
            self._release_those_found_stopped(ctx, containers)
        # By the capsule driver. ⚠️ Given to the container driver, as they
        # were, on a host where the two differ: docker knows nothing of a CRI
        # capsule, finds none of its ids and does nothing, so no exit was
        # recorded and no restart policy or dead sandbox ever acted on.
        if hasattr(self.capsule_driver, 'update_containers_states'):
            self.capsule_driver.update_containers_states(ctx, capsules, self)
            self._release_capsules_that_finished(ctx, capsules)
            self._trim_capsule_logs(capsules)
        elif isinstance(self.driver, driver_module.ContainerDriver):
            self.driver.update_containers_states(ctx, capsules, self)
        else:
            # Capsule-only host whose capsule driver cannot report state yet:
            # capsule status stays as recorded at the end of the last
            # operation until the driver implements this.
            LOG.debug('State sync is not implemented by capsule driver %s',
                      type(self.capsule_driver).__name__)

    def _trim_capsule_logs(self, capsules):
        """Hold what capsules have printed on this node to its size."""
        trim = getattr(self.capsule_driver, 'trim_logs', None)
        if trim is None:
            return
        try:
            trim(capsules)
        except Exception as e:
            LOG.warning('Could not look at the size of capsule logs: %s', e)

    @periodic_task.periodic_task(spacing=_REPORT_TICK, run_immediately=False)
    @context.set_context
    def reclaim_unused_images(self, ctx):
        """Remove images nothing on this node is using any more.

        A container gets a quota for what it writes; the layers underneath
        it get none, and until now nothing ever removed them. A node
        therefore filled up at the pace its tenants pulled, and when it
        filled it failed for every tenant on it -- including the ones who
        had pulled nothing. That is the shape of the problem: the cost
        lands on people who did not cause it.

        What is in use is asked of the runtime, not of Zun's records, so
        an image belonging to something else sharing this runtime is kept.
        Stopped containers count: their image is what they would start
        from. An image the runtime marks as pinned is left alone.

        Removal waits for an image to be seen unused several sweeps
        running. That covers the case a timestamp would have covered --
        an image pulled for a container that does not exist yet -- without
        needing one, which matters because the CRI reports no creation
        time for an image at all.
        """
        if not CONF.compute.reclaim_unused_images:
            return
        self._unused_on_full_disk = {
            driver: self._make_room_for_images(
                driver, self._unused_on_full_disk.get(driver, ()))
            for driver in {self.driver, self.capsule_driver}}
        if not self._due('images',
                         CONF.compute.reclaim_unused_images_interval):
            return
        # ⚠️ Each runtime keeps images of its own, and each is asked for
        # its own. Asked of the driver of containers alone, the images
        # pulled for capsules were never removed where that is docker and
        # capsules are the CRI's: nothing else uses that runtime, so
        # nothing else would have, and the node filled all the same.
        self._unused_images = self._reclaim_images_of(
            self.driver, self._unused_images)
        if self.capsule_driver is not self.driver:
            self._unused_capsule_images = self._reclaim_images_of(
                self.capsule_driver, self._unused_capsule_images)

    def _make_room_for_images(self, driver, seen):
        """Remove unused images now if the disk they are on is filling up.

        seen: the ids of those that were unused at the last look, and are
        what may be removed. ⚠️ Not the others: the container of an image
        that was pulled this moment is not there yet. Returns the ids for
        the next look.
        """
        try:
            path = driver.image_disk_path()
            disk = image_guard.disk_of(path)
            if not disk or disk[1] <= CONF.compute.image_disk_high_percent:
                return ()
            images = driver.list_local_images()
            in_use = driver.images_in_use()
        except Exception as exc:
            LOG.warning('could not see what to remove of %s: %s',
                        type(driver).__name__, exc)
            return ()
        unused = [img for img in images
                  if img['id'] not in in_use and not img.get('pinned') and
                  not image_guard.is_fresh(img['id'])]
        left = {img['id'] for img in unused}
        counted = (self._unused_images if driver is self.driver
                   else self._unused_capsule_images)
        # Those unused for longest first, and of them the largest.
        unused.sort(key=lambda img: (-counted.get(img['id'], 0),
                                     -(img.get('size') or 0)))
        for img in unused:
            if img['id'] not in seen:
                continue
            try:
                driver.remove_local_image(img['id'])
            except Exception as exc:
                self._say_not_removed(img['id'], img, exc)
                continue
            left.discard(img['id'])
            LOG.info('removed unused image %s (%s), %d bytes: %s was %d%% '
                     'full', img['id'][:19],
                     ', '.join(img.get('tags') or []) or 'untagged',
                     img.get('size') or 0, path, disk[1])
            disk = image_guard.disk_of(path) or disk
            if disk[1] <= CONF.compute.image_disk_low_percent:
                return left
        if not left and self._due('image_disk_full:' + path, 600):
            LOG.warning('%s is %d%% full, and no unused image is left to '
                        'remove', path, disk[1])
        return left

    @staticmethod
    def _say_not_removed(image_id, img, exc):
        """Why an unused image is still there, as loud as it deserves.

        One that others were made from, by a commit or a build, is kept
        by the runtime while they are there, used or not, and goes in a
        later sweep after them. That is how images are, said every sweep,
        and not what somebody watching warnings should be woken for.
        """
        if 'dependent child images' in str(exc):
            LOG.debug('unused image %s is kept while images made from it '
                      'are there', image_id[:19])
            return
        LOG.warning('could not remove unused image %s (%s): %s',
                    image_id[:19], img.get('tags'), exc)

    @staticmethod
    def _reclaim_images_of(driver, counted):
        """One sweep over one runtime's images. Returns how often each
        that is still there has been seen unused, for the next sweep.
        """
        try:
            images = driver.list_local_images()
            in_use = driver.images_in_use()
        except Exception as exc:
            # A node that cannot see what it holds removes nothing, and
            # counts nothing: of this runtime, the other is not its matter.
            LOG.warning('could not list images of %s for reclaim: %s',
                        type(driver).__name__, exc)
            return counted

        unused = {img['id'] for img in images
                  if img['id'] not in in_use and not img.get('pinned')}
        # Anything used again, or gone, starts its count over.
        counted = {k: v for k, v in counted.items() if k in unused}
        needed = CONF.compute.reclaim_unused_images_sweeps
        by_id = {img['id']: img for img in images}
        for image_id in unused:
            seen = counted.get(image_id, 0) + 1
            counted[image_id] = seen
            if seen < needed:
                continue
            img = by_id[image_id]
            try:
                driver.remove_local_image(image_id)
            except Exception as exc:
                # Left for the next sweep rather than retried here: an
                # image in use by something this node cannot see fails
                # every time, and saying so once an hour is enough.
                Manager._say_not_removed(image_id, img, exc)
                continue
            counted.pop(image_id, None)
            LOG.info('reclaimed unused image %s (%s), %d bytes',
                     image_id[:19], ', '.join(img.get('tags') or []) or
                     'untagged', img.get('size') or 0)
        return counted

    def network_detach(self, context, container, network):
        @utils.synchronized(container.uuid)
        def do_network_detach():
            if not self._caught_up(container):
                return
            self._do_network_detach(context, container, network)

        utils.spawn_n(do_network_detach)

    @wrap_exception()
    @wrap_container_event(prefix='compute',
                          finish_action=container_actions.NETWORK_DETACH)
    def _do_network_detach(self, context, container, network):
        LOG.debug('Detach network: %(network)s from container: %(container)s.',
                  {'container': container, 'network': network})
        with self._update_task_state(context, container,
                                     consts.NETWORK_DETACHING):
            # NOTE(hongbin): capsule shouldn't reach here
            self.driver.network_detach(context, container, network)

    def network_attach(self, context, container, requested_network):
        @utils.synchronized(container.uuid)
        def do_network_attach():
            if not self._caught_up(container):
                return
            self._do_network_attach(context, container, requested_network)

        utils.spawn_n(do_network_attach)

    @wrap_exception()
    @wrap_container_event(prefix='compute',
                          finish_action=container_actions.NETWORK_ATTACH)
    def _do_network_attach(self, context, container, requested_network):
        LOG.debug('Attach network: %(network)s to container: %(container)s.',
                  {'container': container, 'network': requested_network})
        with self._update_task_state(context, container,
                                     consts.NETWORK_ATTACHING):
            # NOTE(hongbin): capsule shouldn't reach here
            self.driver.network_attach(context, container, requested_network)

    def network_create(self, context, neutron_net_id):
        LOG.debug('Create network')
        return self.driver.create_network(context, neutron_net_id)

    def network_delete(self, context, network):
        LOG.debug('Delete network')
        self.driver.delete_network(context, network)

    def resize_container(self, context, container, patch):
        @utils.synchronized(container.uuid)
        def do_container_resize():
            if not self._caught_up(container):
                return
            self.container_update(context, container, patch)

        utils.spawn_n(do_container_resize)
