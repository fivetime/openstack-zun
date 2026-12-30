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

"""Making a capsule again on another host, after its own lost power.

What the API does of it, in the order it must be done:

  claimed     taken from its host, in one step with the proof that the
              host is off (zun.db: claim_move)
  releasing   what the old host held in Cinder is let go
  scheduling  another host is chosen, and holds it in placement
  rebuilding  that host makes it; from here on the move is that host's

Nothing here runs in the background. Whoever asked for the move asks
again, and a move found where a step left it is taken on from there: each
step can be done twice. Two that ask at once do not both drive it -- the
one who drives writes to the move at every step, and a move written to
within MOVE_IDLE seconds is somebody's.
"""

import random

from oslo_log import log as logging
from oslo_serialization import jsonutils

from zun.api import servicegroup

from zun.common import consts
from zun.common import exception
from zun.common.i18n import _
from zun.compute import notifications
from zun.compute import reasons
import zun.conf
from zun.container import driver as container_driver
from zun.container import ended
from zun.db import api as dbapi
from zun import objects
from zun.volume import at_start
from zun.volume import cinder_workflow

CONF = zun.conf.CONF
LOG = logging.getLogger(__name__)

#: Seconds a move may go unwritten before it counts as left where it is.
MOVE_IDLE = 60

#: What a move still under way reads as, to the one who owns the capsule.
WAITING = ('claimed', 'releasing', 'scheduling')

#: The states of a container of its own that is started where it is moved.
RAN = (consts.RUNNING, consts.PAUSED, consts.RESTARTING)


def known_to_be_off(context, host):
    """Whether a host was forced down and silent since for long enough."""
    silent = dbapi.host_silent_for(context, host)
    return silent is not None and silent >= CONF.host_down_after


class Mover(object):

    def __init__(self, compute_api):
        #: zun.compute.api.API: its scheduler, placement and RPC.
        self.api = compute_api

    # -- asked for ---------------------------------------------------------

    def take(self, context, capsule, host=None):
        """Move a capsule off its host, or go on with the move it is in.

        Returns the move. Raises MoveRefused for one that is not moved.
        """
        move = dbapi.move_under_way(context, capsule.uuid)
        fresh = False
        if move is None:
            self._refuse_unless_movable(context, capsule)
            if capsule.status == consts.CREATING:
                return self._write_off_unmade(context, capsule)
            move, fresh = dbapi.claim_move(
                context, capsule.uuid, CONF.host_down_after,
                {'status': consts.REBUILDING, 'task_state': None,
                 'status_reason': None})
            if fresh:
                LOG.info('Capsule %(uuid)s is taken from %(host)s, which is '
                         'off, to be made on another host (move %(move)s)',
                         {'uuid': capsule.uuid, 'host': move['source_host'],
                          'move': move['uuid']})
                notifications.notify(context, capsule, 'evacuate', 'start',
                                     host=move['source_host'])
        try:
            self._drive(context, capsule.uuid, move, fresh, host)
        except Exception as e:
            # The move is where the step left it, and says why; asked
            # again, it is taken on from there.
            LOG.exception('Move %(move)s of %(uuid)s got no further',
                          {'move': move['uuid'], 'uuid': capsule.uuid})
            dbapi.update_move(context, move['uuid'], {'detail': _said(e)})
        return dbapi.get_move(context, move['uuid'])

    def give_up(self, context, capsule):
        """Give up the move a capsule is in; it ends as an error.

        What was let go stays let go, what another host made is unmade by
        that host, and only then is it written off: a capsule that says
        Error holds no volume and no claim. Returns the move.
        """
        move = dbapi.move_under_way(context, capsule.uuid)
        if move is None:
            last = dbapi.last_move(context, capsule.uuid)
            if last is None:
                raise exception.MoveNotFound(resource=capsule.uuid)
            if last['status'] == 'done':
                raise exception.Conflict(_(
                    'It has been moved, and that is not taken back'))
            # Given up already: the same answer as the first time.
            return last
        if move['status'] != 'abandoning':
            dbapi.update_move(context, move['uuid'],
                              {'status': 'abandoning'},
                              only_from=(move['status'],))
            move = dbapi.get_move(context, move['uuid'])
            if move['status'] == 'done':
                raise exception.Conflict(_(
                    'It has been moved, and that is not taken back'))
            if move['status'] != 'abandoning':
                return move
            LOG.info('Move %(move)s of capsule %(uuid)s is given up',
                     {'move': move['uuid'], 'uuid': capsule.uuid})
        try:
            self._wind_up(context, capsule.uuid, move)
        except Exception as e:
            LOG.exception('Move %(move)s of %(uuid)s could not be wound up '
                          'yet', {'move': move['uuid'], 'uuid': capsule.uuid})
            dbapi.update_move(context, move['uuid'], {'detail': _said(e)})
        return dbapi.get_move(context, move['uuid'])

    def delete(self, context, capsule):
        """Have a capsule deleted whose host is known to be off.

        Its host cannot do it, and may not be back. It is taken from the
        host as for a move, so that what the host has of it is removed
        when the host is back; what the host had attached is let go; and
        the record is given to a host that is up, which deletes what a
        delete deletes -- ports, volumes made for it, the claim, the
        record -- of a capsule that has no sandbox.

        True once that host is told. False when the capsule cannot be
        taken -- its host is not known to be off, or not for long enough,
        or another host has part of it -- and the wish to delete it stays
        on its record, for whoever asks again.
        """
        uuid = capsule.uuid
        move = dbapi.move_under_way(context, uuid)
        mine = False
        if move is None:
            try:
                move, mine = dbapi.claim_move(
                    context, uuid, CONF.host_down_after, {})
            except exception.MoveRefused:
                return False
        if move['dest_host']:
            return False
        if move['status'] != 'abandoning':
            dbapi.update_move(context, move['uuid'],
                              {'status': 'abandoning',
                               'reason': 'move.deleted'},
                              only_from=WAITING)
            move = dbapi.get_move(context, move['uuid'])
            if move['status'] != 'abandoning' or move['dest_host']:
                return False
        elif not mine and dbapi.lease_move(
                context, move['uuid'], 'abandoning', MOVE_IDLE) is None:
            # Another is at it now: the request, or a host that found the
            # wish to delete it. Done twice, two hosts would be given the
            # record. A move being given up is not a delete under way.
            return move['reason'] == 'move.deleted'
        live = self._a_host_that_is_up(context, but=move['source_host'])
        if live is None:
            return False
        kind = type(capsule)
        try:
            self._release(context, uuid, kind, move['uuid'])
        except Exception as e:
            LOG.exception('%s, on a host that is off, cannot be deleted '
                          'yet: a volume was not let go', uuid)
            dbapi.update_move(context, move['uuid'], {'detail': _said(e)})
            return False
        taken = kind.get_by_uuid(context, uuid)
        taken.host = live
        taken.task_state = consts.CONTAINER_DELETING
        taken.save(context)
        LOG.info('%(uuid)s was on %(host)s, which is off: %(live)s deletes '
                 'it (move %(move)s)',
                 {'uuid': uuid, 'host': move['source_host'], 'live': live,
                  'move': move['uuid']})
        # Forced: it is deleted whatever state its record was left in,
        # and nothing of it is there to be stopped first.
        self.api.rpcapi.container_delete(
            context, taken, not isinstance(taken, objects.Capsule))
        return True

    def delete_what_was_to_be(self, context):
        """Delete the capsules a host that is off was asked to delete.

        Asked while it was only not heard from, the wish stayed on the
        record for the host to carry out, and nobody need ask again: not
        every caller does. Any host that is up may do this, and several
        doing it do no harm (see delete). Returns how many it took on.
        """
        taken = 0
        for host in dbapi.hosts_known_to_be_off(context,
                                                CONF.host_down_after):
            for capsule in objects.Capsule.list(
                    context, filters={
                        'host': host,
                        'task_state': consts.CONTAINER_DELETING}):
                try:
                    taken += bool(self.delete(context, capsule))
                except Exception:
                    LOG.exception('Capsule %s, to be deleted on a host that '
                                  'is off, was not taken on', capsule.uuid)
        return taken

    @staticmethod
    def _a_host_that_is_up(context, but):
        group = servicegroup.ServiceGroup()
        up = [service.host
              for service in objects.ZunService.list_by_binary(
                  context, 'zun-compute')
              if service.host != but and not service.forced_down and
              group.service_is_up(service)]
        return random.choice(up) if up else None

    def _write_off_unmade(self, context, capsule):
        """End a capsule its host was still making when it lost power.

        It is not made elsewhere: how far the making got is not known,
        and its owner, told that nothing of it ran, makes another. It is
        taken from the host all the same, so that what the host has of
        it is removed when the host is back, and written off only after
        what it held is let go.
        """
        move, fresh = dbapi.claim_move(
            context, capsule.uuid, CONF.host_down_after, {})
        if fresh:
            LOG.info('Capsule %(uuid)s was being created on %(host)s, which '
                     'is off: it is not moved, and ends as an error (move '
                     '%(move)s)', {'uuid': capsule.uuid,
                                   'host': move['source_host'],
                                   'move': move['uuid']})
            dbapi.update_move(context, move['uuid'],
                              {'status': 'abandoning',
                               'reason': 'move.was-being-created'},
                              only_from=('claimed',))
        return self.give_up(context, capsule)

    @staticmethod
    def _why_it_ended(capsule, move):
        """What the owner of a written-off capsule reads."""
        if not isinstance(capsule, objects.Capsule):
            return reasons.NOT_MOVED
        if move.get('reason') == 'move.was-being-created' and not any(
                getattr(member, 'started_at', None)
                for member in (list(capsule.init_containers or []) +
                               list(capsule.containers or []))):
            # Nothing of it ever ran: said in the words of a sandbox that
            # did not start, which is what a caller makes another for.
            return reasons.SANDBOX_NOT_STARTED
        return reasons.NOT_MOVED

    @staticmethod
    def _kind(move):
        """The class of what a move moves: a capsule, or a container."""
        if move.get('resource_type') == 'container':
            return objects.Container
        return objects.Capsule

    def _wind_up(self, context, uuid, move):
        capsule = self._kind(move).get_by_uuid(context, uuid)
        if move['dest_host']:
            # Another host has it, or part of it, or is about to be told:
            # only that host can say the volumes are let go. If it is off
            # too, the move stays as it is until it can. By the move and
            # not by the capsule's record, which is written a moment
            # after the move is.
            if capsule.host != move['dest_host']:
                capsule.host = move['dest_host']
                capsule.save(context)
            if isinstance(capsule, objects.Capsule):
                self.api.rpcapi.capsule_move_abandon(context, capsule,
                                                     move['uuid'])
            else:
                self.api.rpcapi.container_move_abandon(context, capsule,
                                                       move['uuid'])
            return
        self._release(context, uuid, self._kind(move), move['uuid'])
        self.api.scheduler_client.placement_client. \
            delete_allocation_for_container(context, uuid)
        capsule.status = consts.ERROR
        capsule.task_state = None
        capsule.status_reason = self._why_it_ended(capsule, move)
        capsule.save(context)
        dbapi.update_move(context, move['uuid'],
                          {'status': 'abandoned', 'detail': None},
                          only_from=('abandoning',))

    def _refuse_unless_movable(self, context, capsule):
        """Say, by the first reason that holds, why it is not moved."""
        if not capsule.host:
            raise exception.MoveHostNotFenced()
        silent = dbapi.host_silent_for(context, capsule.host)
        if silent is None:
            raise exception.MoveHostNotFenced()
        if silent < CONF.host_down_after:
            raise exception.MoveFencedTooRecent(
                retry_after=CONF.host_down_after - int(silent))
        if self._finished(capsule) or capsule.status in (
                consts.ERROR, consts.DEAD):
            # Nothing of it runs, and nothing of it would by itself:
            # moving it would run what has ended.
            raise exception.MoveOfFinished()
        if (capsule.task_state == consts.CONTAINER_DELETING or
                capsule.status in (consts.DELETING, consts.DELETED) or
                getattr(capsule, 'auto_remove', False)):
            raise exception.MoveOfBeingDeleted()
        if (not isinstance(capsule, objects.Capsule) and
                capsule.status not in RAN + (consts.CREATING,)):
            # Stopped, or never started: it is not started elsewhere, and
            # stays its host's, to be started or deleted there.
            raise exception.MoveOfFinished()
        if not self._another_host_could(context, capsule):
            raise exception.MoveNoCompatibleHost()

    @staticmethod
    def _finished(capsule):
        """Whether moving it would run again what has run to its end.

        By its own state and restart policies, the way its host judged
        it; nothing of what it runs is looked at.
        """
        return ended.finished(capsule)

    @staticmethod
    def _another_host_could(context, capsule):
        """Whether any host but its own runs capsules of its runtime.

        Not whether one has room now: that changes, and is waited for.
        """
        if not isinstance(capsule, objects.Capsule):
            nodes = objects.ComputeNode.list(context)
            others = {node.hostname for node in nodes} - {capsule.host}
            return bool(others - Mover._not_of_its_kind(nodes, capsule))
        for node in objects.ComputeNode.list(context):
            if node.hostname == capsule.host:
                continue
            runtimes = node.capsule_runtimes
            if runtimes is None:
                runtimes = node.runtimes or []
            if not capsule.runtime or capsule.runtime in runtimes:
                return True
        return False

    @staticmethod
    def _not_of_its_kind(nodes, container):
        """The hosts that would not make a container as its own did.

        A container is made again by the program that made it, docker or
        the CRI: what the two take, and how what they make behaves, is
        not the same. A host that has not said which it has -- its own
        among them, if it lost power before it could -- counts as
        neither.
        """
        kinds = {node.hostname: node.container_driver for node in nodes}
        own = kinds.get(container.host)
        return {node.hostname for node in nodes
                if own is None or node.container_driver != own or (
                    container.runtime and
                    container.runtime not in (node.runtimes or []))}

    # -- the steps ---------------------------------------------------------

    def _drive(self, context, uuid, move, fresh, host):
        move_uuid = move['uuid']
        status = move['status']
        if status not in WAITING:
            if status == 'rebuilding':
                self._hand_over(context, uuid, move)
            return
        if not fresh and dbapi.lease_move(context, move['uuid'], status,
                                          MOVE_IDLE) is None:
            # Somebody is at it.
            return
        if status == 'claimed':
            move = dbapi.update_move(context, move['uuid'],
                                     {'status': 'releasing'},
                                     only_from=('claimed',))
            if move is None:
                return
        if move['status'] == 'releasing':
            self._release(context, uuid, self._kind(move),
                          move['uuid'])
            move = dbapi.update_move(context, move['uuid'],
                                     {'status': 'scheduling', 'detail': None},
                                     only_from=('releasing',))
            if move is None:
                return
        if move['status'] == 'scheduling':
            dest = self._choose(context, uuid, move, host)
            if dest is None:
                return
            move = dbapi.update_move(
                context, move['uuid'],
                {'status': 'rebuilding', 'dest_host': dest, 'detail': None},
                only_from=('scheduling',))
            if move is None:
                self._unclaim_if_given_up(context, uuid, move_uuid)
                return
            self._hand_over(context, uuid, move)

    def _unclaim_if_given_up(self, context, uuid, move_uuid):
        """Give back what was claimed for a move given up meanwhile.

        Choosing a host takes a while, and the one who asked may have
        given the move up by the time it is done: whoever wound it up
        gave back what was held then, which was before this.
        """
        now = dbapi.get_move(context, move_uuid)
        if now['status'] in ('abandoning', 'abandoned', 'error') and \
                not now['dest_host']:
            LOG.info('Move %(move)s of %(uuid)s was given up while a host '
                     'was chosen for it: what was claimed is given back',
                     {'move': move_uuid, 'uuid': uuid})
            self.api.scheduler_client.placement_client. \
                delete_allocation_for_container(context, uuid)

    def _members(self, capsule):
        if not isinstance(capsule, objects.Capsule):
            # A container of its own holds its volumes itself.
            return [capsule]
        return (list(capsule.init_containers or []) +
                list(capsule.containers or []))

    def _release(self, context, uuid, kind=None, move_uuid=None):
        """Let go, in Cinder, of the volumes the old host had attached.

        Before another host attaches them, and not after: both attachments
        are made for the same container, and ending "its" attachment then
        would end the new one.

        Which they were is kept with the move first. Nothing is done on
        the old host here, and one that was only thought to be without
        power still has them connected when it is back: the move is what
        tells it which to let go, the connection being forgotten below.
        """
        capsule = (kind or objects.Capsule).get_by_uuid(context, uuid)
        cinder = cinder_workflow.CinderWorkflow(context)
        connected = []
        for member in self._members(capsule):
            for volmap in objects.VolumeMapping.list_by_container(
                    context, member.uuid):
                if (volmap.volume_provider != 'cinder' or
                        at_start.waiting(volmap) or
                        not volmap.connection_info):
                    continue
                connected.append(volmap)
        if move_uuid and connected:
            dbapi.keep_move_volumes(
                context, move_uuid,
                [_as_connected(volmap) for volmap in connected])
        attached = []
        for volmap in connected:
            if cinder.release_from_a_host_that_is_off(volmap):
                LOG.info('Volume %(volume)s is released from the host '
                         'capsule %(uuid)s was on',
                         {'volume': volmap.cinder_volume_id,
                          'uuid': uuid})
            attached.append(volmap)
        # Only when every one is let go: the connection of one says how the
        # others of the same volume are let go.
        for volmap in attached:
            volmap.connection_info = None
            volmap.host = None
            volmap.save(context)

    def _choose(self, context, uuid, move, host):
        """Have another host hold the capsule in placement; its name.

        None when no host has room now: the move waits, and says so.
        """
        capsule = self._kind(move).get_by_uuid(context, uuid)
        source = move['source_host']
        extra_spec = {'ignore_hosts': [source]}
        if not isinstance(capsule, objects.Capsule):
            # By the host it was on: its record may name another by now.
            was_on = capsule.obj_clone()
            was_on.host = source
            extra_spec['ignore_hosts'] = sorted(
                {source} | self._not_of_its_kind(
                    objects.ComputeNode.list(context), was_on))
        if host:
            extra_spec['requested_host'] = host
        # What it asked for when it was created was not kept. The host it
        # was on met it, so a host like that one does too.
        try:
            service = objects.ZunService.get_by_host_and_binary(
                context, source, 'zun-compute')
            if service is not None and service.availability_zone:
                extra_spec['availability_zone'] = service.availability_zone
            node = objects.ComputeNode.get_by_name(context, source)
            trait = container_driver.ARCH_TRAITS.get(
                container_driver.ARCH_ALIASES.get(
                    (node.architecture or '').lower(),
                    (node.architecture or '').lower()))
            if trait:
                extra_spec['trait:%s' % trait] = 'required'
        except Exception as e:
            LOG.warning('Could not read what host %(host)s was like: '
                        '%(err)s', {'host': source, 'err': e})
        # What the old host held for it goes first: holding both would
        # count it twice, and nothing runs there.
        self.api.scheduler_client.placement_client. \
            delete_allocation_for_container(context, uuid)
        try:
            host_state = self.api._schedule_container(context, capsule,
                                                      extra_spec)
        except exception.NoValidHost:
            dbapi.update_move(context, move['uuid'],
                              {'detail': 'no host has room for it now'},
                              only_from=('scheduling',))
            return None
        return host_state['host']

    def _hand_over(self, context, uuid, move):
        """Name the new host on the record and tell it to make the capsule.

        Told again whenever asked: a host that is at it ignores that, and
        one whose try failed tries again.
        """
        capsule = self._kind(move).get_by_uuid(context, uuid)
        if capsule.host != move['dest_host']:
            capsule.host = move['dest_host']
            capsule.save(context)
        if dbapi.get_move(context, move['uuid'])['status'] != 'rebuilding':
            # Given up meanwhile. The record names the new host either
            # way: that is who winds it up.
            return
        if isinstance(capsule, objects.Capsule):
            self.api.rpcapi.capsule_move(context, capsule, move['uuid'])
        else:
            self.api.rpcapi.container_move(context, capsule, move['uuid'])


def _as_connected(volmap):
    """What a host is told to look for of a volume it had connected.

    Its kind and the name its backend knows it by, and no more of the
    connection: the rest is how to get in, which a record has no need to
    hold twice.
    """
    try:
        connection = jsonutils.loads(volmap.connection_info)
    except (TypeError, ValueError):
        connection = {}
    return {'volume': volmap.cinder_volume_id,
            'type': connection.get('driver_volume_type'),
            'name': (connection.get('data') or {}).get('name')}


def _said(error):
    return ('%s: %s' % (type(error).__name__, error))[:255]


def status_for_owner(move, capsule_status=None):
    """What its owner reads of a capsule's last move, or None.

    moving: it is being made on another host after its own lost power.
    waiting: that cannot go on for now and will be tried again; the
    capsule's status_reason, where there is one, says why. failed: the
    move was given up or cannot be made, and the capsule is the Error
    that left.
    """
    if move is None or move['status'] == 'done':
        return None
    if move['status'] == 'abandoning':
        return 'failed'
    if move['status'] in ('error', 'abandoned'):
        # Deleted and made anew, or mended since, it is not that Error.
        return 'failed' if capsule_status in (None, consts.ERROR) else None
    return 'waiting' if move.get('detail') else 'moving'
