# Copyright 2013 Hewlett-Packard Development Company, L.P.
#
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

"""SQLAlchemy storage backend."""

import hashlib
import math
import re
import threading

from oslo_db import api as oslo_db_api
from oslo_db import exception as db_exc
from oslo_db.sqlalchemy import enginefacade
from oslo_db.sqlalchemy import utils as db_utils
from oslo_utils import importutils
from oslo_utils import strutils
from oslo_utils import timeutils
from oslo_utils import uuidutils
import sqlalchemy as sa
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import contains_eager
from sqlalchemy.orm.exc import MultipleResultsFound
from sqlalchemy.orm.exc import NoResultFound
from sqlalchemy.sql.expression import desc
from sqlalchemy.sql import func

from zun.common import consts
from zun.common import crypt
from zun.common import exception
from zun.common.i18n import _
import zun.conf
from zun.db.sqlalchemy import models

profiler_sqlalchemy = importutils.try_import('osprofiler.sqlalchemy')

CONF = zun.conf.CONF

_CONTEXT = threading.local()

#: What the database says of a value its column cannot hold.
_TOO_LONG = re.compile(r"Data too long for column '(\w+)'")

#: What update_container reports a container held before the write.
_PREVIOUS_FIELDS = ('status', 'task_state', 'container_id', 'exit_code',
                    'restart_count', 'oom_killed', 'health', 'finished_at',
                    'started_at', 'sequence')

#: The fields whose change is a change of the container's state, to a
#: reader of its notifications: a write that moves one of them takes the
#: next number in the container's sequence.
_SEQUENCED_FIELDS = ('status', 'task_state', 'exit_code', 'restart_count',
                     'oom_killed', 'health', 'cpu', 'memory', 'disk',
                     # A run that began or ended is a change of its own:
                     # a restart may be told by nothing else, and a
                     # reader that keeps one event per number would drop
                     # it as the one before.
                     'started_at', 'finished_at')


#: For a write that does not care what the record has become since.
ANY_SEQUENCE = object()


def _moved(new, old):
    """Whether a write changes a value, a moment's zone aside."""
    if hasattr(new, 'tzinfo') and hasattr(old, 'tzinfo'):
        return new.replace(tzinfo=None) != old.replace(tzinfo=None)
    return new != old


def get_backend():
    """The backend is this module itself."""
    return Connection()


def _session_for_read():
    return _wrap_session(enginefacade.reader.using(_CONTEXT))


# NOTE(mnasiadka): Please add @oslo_db_api.retry_on_deadlock decorator to
# any new methods using _session_for_write (as deadlocks happen on write), so
# that oslo_db is able to retry in case of deadlocks.
# NOTE(fivetime): oslo.db reads that mark off the method the caller names
# (DBAPI.__getattr__), so it has to be on the method called from outside. On
# a method inside, one only another method here calls, nothing reads it.
def _session_for_write():
    return _wrap_session(enginefacade.writer.using(_CONTEXT))


class _db_utcnow(sa.sql.expression.FunctionElement):
    """The time by the clock of the database, which all processes share."""
    type = sa.DateTime()
    inherit_cache = True


@compiles(_db_utcnow)
def _db_utcnow_default(element, compiler, **kw):
    return 'CURRENT_TIMESTAMP'


@compiles(_db_utcnow, 'mysql')
def _db_utcnow_mysql(element, compiler, **kw):
    # CURRENT_TIMESTAMP is in the time zone of the session there.
    return 'UTC_TIMESTAMP()'


def _wrap_session(session):
    if CONF.profiler.enabled and CONF.profiler.trace_sqlalchemy:
        session = profiler_sqlalchemy.wrap_session(sa, session)
    return session


def add_identity_filter(query, value):
    """Adds an identity filter to a query.

    Filters results by ID, if supplied value is a valid integer.
    Otherwise attempts to filter results by UUID.

    :param query: Initial query to add filter to.
    :param value: Value for filtering results by.
    :return: Modified query.
    """
    if strutils.is_int_like(value):
        return query.filter_by(id=value)
    elif uuidutils.is_uuid_like(value):
        return query.filter_by(uuid=value)
    else:
        raise exception.InvalidIdentity(identity=value)


def _paginate_query(model, limit=None, marker=None, sort_key=None,
                    sort_dir=None, query=None, default_sort_key='id'):
    if not query:
        raise exception.ZunException('query cannot be none')
    sort_keys = [default_sort_key]
    if sort_key and sort_key not in sort_keys:
        sort_keys.insert(0, sort_key)
    try:
        query = db_utils.paginate_query(query, model, limit, sort_keys,
                                        marker=marker, sort_dir=sort_dir)
    except db_exc.InvalidSortKey:
        raise exception.InvalidParameterValue(
            _('The sort_key value "%(key)s" is an invalid field for sorting')
            % {'key': sort_key})
    return query.all()


class Connection(object):
    """SqlAlchemy connection."""

    def __init__(self):
        pass

    def _add_project_filters(self, context, query):
        if context.is_admin and context.all_projects:
            return query

        if context.project_id:
            query = query.filter_by(project_id=context.project_id)
        else:
            query = query.filter_by(user_id=context.user_id)

        return query

    def _add_filters(self, query, model, filters=None, filter_names=None):
        """Generic way to add filters to a Zun model"""
        if not filters:
            return query

        if not filter_names:
            filter_names = []

        for name in filter_names:
            if name in filters:
                value = filters[name]
                if isinstance(value, list):
                    column = getattr(model, name)
                    query = query.filter(column.in_(value))
                else:
                    column = getattr(model, name)
                    query = query.filter(column == value)

        return query

    def _add_containers_filters(self, query, filters):
        filter_names = ['name', 'image', 'project_id', 'user_id',
                        'memory', 'host', 'task_state', 'status',
                        'auto_remove', 'uuid', 'capsule_id', 'id']

        return self._add_filters(query, models.Container, filters=filters,
                                 filter_names=filter_names)

    @staticmethod
    def _filter_by_labels(containers, labels):
        """Keep the containers carrying every label asked for.

        Applied after the query rather than in it: labels are stored as a
        serialized column, and matching a key inside one with SQL means
        matching text, which depends on how the value happened to be
        written. What this saves is not the database round trip -- that is
        local to the API -- but sending every container of a project over
        the wire for the caller to discard, which is what a client with no
        label filter has to do.

        A label given without a value matches on the key alone, as docker
        does; several labels must all match.
        """
        if not labels:
            return containers
        if isinstance(labels, dict):
            wanted = labels
        else:
            wanted = {}
            for item in labels:
                key, _sep, value = item.partition('=')
                wanted[key] = value if _sep else None
        kept = []
        for container in containers:
            have = container.labels or {}
            if all(key in have and (value is None or have[key] == value)
                   for key, value in wanted.items()):
                kept.append(container)
        return kept

    def _add_container_type_filter(self, container_type, query):
        if container_type != consts.TYPE_ANY:
            query = query.filter_by(container_type=container_type)
        return query

    def list_containers(self, context, container_type, filters=None,
                        limit=None, marker=None, sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.Container)
            query = self._add_project_filters(context, query)
            query = self._add_container_type_filter(container_type, query)
            labels = (filters or {}).pop('labels', None)
            query = self._add_containers_filters(query, filters)
            if not labels or not limit:
                containers = _paginate_query(models.Container, limit, marker,
                                             sort_key, sort_dir, query)
                return self._filter_by_labels(containers, labels)
            # Labels are matched after the rows are read, so a page cut to
            # its size first comes back short, and a short page is taken
            # for the last. It is filled from the rows that follow, and
            # ends at the last it kept: the next begins after that one.
            kept = []
            while len(kept) < limit:
                rows = _paginate_query(models.Container, limit, marker,
                                       sort_key, sort_dir, query)
                kept.extend(self._filter_by_labels(rows, labels))
                if len(rows) < limit:
                    break
                marker = rows[-1]
            return kept[:limit]

    def list_container_fields(self, context, container_type, fields,
                              filters=None, limit=None, marker=None,
                              sort_key=None, sort_dir=None):
        """The named columns of matching containers, as dicts.

        Those columns and no others are read, and nothing is loaded
        beside the row: a listing of everything there is costs one query
        a page however many there are.
        """
        columns = [getattr(models.Container, name) for name in fields]
        with _session_for_read() as session:
            query = session.query(*columns)
            query = self._add_project_filters(context, query)
            query = self._add_container_type_filter(container_type, query)
            query = self._add_containers_filters(query, filters)
            rows = _paginate_query(models.Container, limit, marker,
                                   sort_key, sort_dir, query)
            return [dict(zip(fields, row)) for row in rows]

    def hosts_of_containers(self, context, uuids, chunk=500):
        """{uuid: host} of the rows there are among these uuids.

        Of every project and every kind -- a capsule, a container, a
        member of a capsule -- because it is asked by a node about what
        its runtime holds, and that is all of them. Only these rows are
        read, however many others there are.
        """
        uuids = sorted(set(uuids))
        found = {}
        with _session_for_read() as session:
            for start in range(0, len(uuids), chunk):
                rows = session.query(
                    models.Container.uuid, models.Container.host).filter(
                        models.Container.uuid.in_(
                            uuids[start:start + chunk]))
                found.update({uuid: host for uuid, host in rows})
        return found

    def _validate_unique_container_name(self, context, name):
        with _session_for_read() as session:
            if not CONF.compute.unique_container_name_scope:
                return
            lowername = name.lower()
            base_query = session.query(models.Container).\
                filter(func.lower(models.Container.name) == lowername)
            if CONF.compute.unique_container_name_scope == 'project':
                container_with_same_name = base_query.\
                    filter_by(project_id=context.project_id).count()
            elif CONF.compute.unique_container_name_scope == 'global':
                container_with_same_name = base_query.count()
            else:
                return

            if container_with_same_name > 0:
                raise exception.ContainerAlreadyExists(field='name',
                                                       value=lowername)

    def _ensure_quota_lock(self, project_id):
        """The project's row in quota_locks, in a transaction of its own.

        Two requests that find none both insert, and one of them fails.
        """
        try:
            with _session_for_write() as session:
                if not session.query(models.QuotaLock).filter_by(
                        project_id=project_id).first():
                    session.add(models.QuotaLock(project_id=project_id,
                                                 serial=0))
                    session.flush()
        except db_exc.DBDuplicateEntry:
            pass

    @staticmethod
    def _lock_quota(session, project_id):
        """Keep others from taking from the project's quota until commit.

        Has to come before anything is read in the transaction: what it
        reads is fixed by the first read, and has to be what the request
        before this one left. It has to change the row, too -- a write
        that changes nothing is no conflict to another Galera node.
        """
        if not session.query(models.QuotaLock).filter_by(
                project_id=project_id).update(
                    {'serial': models.QuotaLock.serial + 1},
                    synchronize_session=False):
            # Made through another node and not here yet. Run again.
            raise db_exc.DBDeadlock()

    @staticmethod
    def _resizes_reserved(session, project_id):
        """{container uuid: (cpu, memory)} still to come, over the record."""
        rows = session.query(models.QuotaReservation,
                             models.Container.cpu,
                             models.Container.memory).\
            join(models.Container,
                 models.Container.uuid ==
                 models.QuotaReservation.container_uuid).\
            filter(models.QuotaReservation.project_id == project_id).\
            filter(models.QuotaReservation.expires_at >
                   timeutils.utcnow()).all()
        extra = {}
        for asked, cpu, memory in rows:
            before = extra.get(asked.container_uuid, (0, 0))
            extra[asked.container_uuid] = (
                max(before[0], (asked.cpu or 0) - (cpu or 0)),
                max(before[1], (asked.memory or 0) - int(memory or 0)))
        return extra

    @staticmethod
    def _disk_not_asked_for(session):
        """What a container with no disk size gets from its node.

        The node writes it into the record, some time after the create.
        """
        if session.query(models.ComputeNode.uuid).filter(
                models.ComputeNode.disk_quota_supported.is_(True)).first():
            return CONF.default_disk or 0
        return 0

    @staticmethod
    def _taking_from_quota(query, project_id):
        """The records of a project that its quota is taken by.

        Its containers, and its capsules: each capsule one, with the CPU,
        memory and disk of the whole of it, which is why its members are
        not among them. Not a capsule that has finished and given back
        what it held.
        """
        return query.filter_by(project_id=project_id).filter(sa.or_(
            models.Container.container_type == consts.TYPE_CONTAINER,
            sa.and_(models.Container.container_type == consts.TYPE_CAPSULE,
                 func.coalesce(models.Container.status_detail, '') !=
                 consts.CAPSULE_RELEASED)))

    def _refuse_over_quota(self, session, project_id, adding, limits):
        """Raise if the project would have more than its limits.

        Under the project's lock. Only what is being added to is looked
        at: a project over its limit can still make a container smaller.
        """
        mine = self._taking_from_quota(session.query(
            func.count(models.Container.id),
            func.sum(models.Container.cpu),
            func.sum(models.Container.memory),
            func.sum(models.Container.disk)), project_id).one()
        used = dict(zip(('containers', 'cpu', 'memory', 'disk'),
                        (float(value or 0) for value in mine)))
        for cpu, memory in self._resizes_reserved(session,
                                                  project_id).values():
            used['cpu'] += cpu
            used['memory'] += memory
        if adding.get('disk'):
            sizeless = session.query(models.Container.id).\
                filter_by(project_id=project_id).\
                filter_by(container_type=consts.TYPE_CONTAINER).\
                filter_by(status=consts.CREATING).\
                filter(func.coalesce(models.Container.disk, 0) == 0).count()
            if sizeless:
                used['disk'] += sizeless * self._disk_not_asked_for(session)
        overs = []
        for resource, more in adding.items():
            limit = limits.get(resource)
            if not more or limit is None or limit < 0:
                continue
            if round(used[resource] + float(more), 3) > limit:
                overs.append(resource)
        if overs:
            raise exception.OverQuota(overs=sorted(overs))

    @oslo_db_api.retry_on_deadlock
    def reserve_container_resize(self, context, container_uuid, cpu, memory,
                                 limits, expires_at):
        with _session_for_read() as session:
            row = session.query(models.Container.project_id).filter_by(
                uuid=container_uuid).first()
        if not row:
            raise exception.ContainerNotFound(container=container_uuid)
        project_id = row.project_id
        self._ensure_quota_lock(project_id)
        with _session_for_write() as session:
            self._lock_quota(session, project_id)
            session.query(models.QuotaReservation).\
                filter_by(project_id=project_id).\
                filter(models.QuotaReservation.expires_at <=
                       timeutils.utcnow()).\
                delete(synchronize_session=False)
            now = session.query(models.Container.cpu,
                                models.Container.memory).filter_by(
                                    uuid=container_uuid).first()
            if not now:
                raise exception.ContainerNotFound(container=container_uuid)
            coming = self._resizes_reserved(session, project_id).get(
                container_uuid, (0, 0))
            more = {
                'cpu': (cpu or 0) - (now.cpu or 0) - coming[0],
                'memory': (memory or 0) - int(now.memory or 0) - coming[1]}
            self._refuse_over_quota(
                session, project_id,
                {key: value for key, value in more.items() if value > 0},
                limits)
            reservation = models.QuotaReservation(
                project_id=project_id, container_uuid=container_uuid,
                cpu=cpu, memory=memory, expires_at=expires_at)
            session.add(reservation)
            session.flush()
            return reservation.id

    @oslo_db_api.retry_on_deadlock
    def release_container_resize(self, context, reservation_id):
        with _session_for_write() as session:
            session.query(models.QuotaReservation).filter_by(
                id=reservation_id).delete(synchronize_session=False)

    @oslo_db_api.retry_on_deadlock
    def size_capsule_within_quota(self, context, capsule_uuid, size, limits):
        """Record what a capsule asks for, if its project's quota has it.

        A capsule's record is made first, for its id, and counted as one
        then; what it asks for is the sum of its members', known once
        they are read.

        :param size: its cpu, memory and disk
        :raises: OverQuota
        """
        with _session_for_read() as session:
            row = session.query(models.Container.project_id).filter_by(
                uuid=capsule_uuid).first()
        if not row:
            raise exception.ContainerNotFound(container=capsule_uuid)
        self._ensure_quota_lock(row.project_id)
        with _session_for_write() as session:
            self._lock_quota(session, row.project_id)
            now = session.query(models.Container).filter_by(
                uuid=capsule_uuid).first()
            if not now:
                raise exception.ContainerNotFound(container=capsule_uuid)
            more = {
                'cpu': float(size.get('cpu') or 0) - float(now.cpu or 0),
                'memory': (int(size.get('memory') or 0) -
                           int(now.memory or 0)),
                'disk': int(size.get('disk') or 0) - int(now.disk or 0)}
            self._refuse_over_quota(
                session, row.project_id,
                {key: value for key, value in more.items() if value > 0},
                limits)
            now.update({key: value for key, value in size.items()
                        if key in ('cpu', 'memory', 'disk')})

    @oslo_db_api.retry_on_deadlock
    def create_container(self, context, values, quota_limits=None):
        try:
            return self._create_container(context, values, quota_limits)
        except exception.ContainerAlreadyExists:
            # The key of (project, client_token) refused it, or the uuid's
            # did. Asked once the insert is rolled back: which.
            held = self._made_for_token(values)
            if held:
                raise exception.DuplicateClientToken(uuid=held)
            raise

    @staticmethod
    def _made_for_token(values):
        """The uuid of what the project already has for this token."""
        token = values.get('client_token')
        if not token:
            return None
        with _session_for_read() as session:
            row = session.query(models.Container.uuid).filter_by(
                project_id=values.get('project_id'),
                client_token=token).first()
        return row[0] if row else None

    def _create_container(self, context, values, quota_limits=None):
        if quota_limits is not None:
            self._ensure_quota_lock(values['project_id'])
        with _session_for_write() as session:
            if quota_limits is not None:
                self._lock_quota(session, values['project_id'])
                self._refuse_over_quota(
                    session, values['project_id'],
                    {'containers': 1,
                     'cpu': float(values.get('cpu') or 0),
                     'memory': int(values.get('memory') or 0),
                     # A capsule's is not known yet: it is the sum of its
                     # members', claimed once they are read
                     # (size_capsule_within_quota).
                     'disk': (int(values.get('disk') or 0) or (
                         self._disk_not_asked_for(session)
                         if values.get('container_type') ==
                         consts.TYPE_CONTAINER else 0))},
                    quota_limits)
            # ensure defaults are present for new containers
            if not values.get('uuid'):
                values['uuid'] = uuidutils.generate_uuid()

            if values.get('name'):
                self._validate_unique_container_name(context, values['name'])

            container = models.Container()
            container.update(values)
            try:
                session.add(container)
                session.flush()
            except db_exc.DBDuplicateEntry:
                raise exception.ContainerAlreadyExists(field='UUID',
                                                       value=values['uuid'])
            except db_exc.DBDataError as exc:
                too_long = _TOO_LONG.search(str(exc))
                if not too_long:
                    raise
                column = too_long.group(1)
                longest = getattr(
                    models.Container.__table__.c[column].type, 'length',
                    None)
                if longest:
                    raise exception.Invalid(_(
                        'The %(field)s of the container is too long: at '
                        'most %(longest)d characters') % {
                            'field': column, 'longest': longest})
                raise exception.Invalid(_(
                    'The %s of the container is larger than can be kept: '
                    'at most 64 KiB, written as JSON') % column)
            return container

    def get_container_by_uuid(self, context, container_type, container_uuid):
        with _session_for_read() as session:
            query = session.query(models.Container)
            query = self._add_project_filters(context, query)
            query = self._add_container_type_filter(container_type, query)
            query = query.filter_by(uuid=container_uuid)
            try:
                return query.one()
            except NoResultFound:
                raise exception.ContainerNotFound(container=container_uuid)

    def get_container_by_name(self, context, container_type, container_name):
        with _session_for_read() as session:
            query = session.query(models.Container)
            query = self._add_project_filters(context, query)
            query = self._add_container_type_filter(container_type, query)
            query = query.filter_by(name=container_name)
            try:
                return query.one()
            except NoResultFound:
                raise exception.ContainerNotFound(container=container_name)
            except MultipleResultsFound:
                raise exception.Conflict('Multiple containers exist with same '
                                         'name. Please use the container uuid '
                                         'instead.')

    @oslo_db_api.retry_on_deadlock
    def destroy_container(self, context, container_type, container_id):
        with _session_for_write() as session:
            query = session.query(models.Container)
            query = self._add_container_type_filter(container_type, query)
            query = add_identity_filter(query, container_id)
            uuids = [row.uuid for row in query]
            count = query.delete()
            if count != 1:
                raise exception.ContainerNotFound(container=container_id)
            # A move of it that was under way has nothing left to move:
            # ended here, with the record, or whoever asked for the move
            # waits for it and the host it was taken from never has all
            # its moves over.
            now = session.query(_db_utcnow()).scalar()
            session.query(models.ContainerMove).filter(
                models.ContainerMove.resource_uuid.in_(uuids),
                models.ContainerMove.under_way.isnot(None)).update(
                    {'status': 'abandoned', 'reason': 'move.deleted',
                     'under_way': None, 'updated_at': now,
                     'finished_at': now}, synchronize_session=False)

    # Marked here, where oslo.db reads it: off the method a caller
    # names. On the one below that does the writing nothing saw it, and
    # a write ended by a deadlock was the caller's error.
    @oslo_db_api.retry_on_deadlock
    def update_container(self, context, container_type, container_id, values,
                         if_sequence=ANY_SEQUENCE):
        # NOTE(dtantsur): this can lead to very strange errors
        if 'uuid' in values:
            msg = _("Cannot overwrite UUID for an existing Container.")
            raise exception.InvalidParameterValue(err=msg)

        if 'name' in values:
            self._validate_unique_container_name(context, values['name'])

        return self._do_update_container(container_type, container_id, values,
                                         if_sequence)

    def _do_update_container(self, container_type, container_id, values,
                             if_sequence=ANY_SEQUENCE):
        with _session_for_write() as session:
            query = session.query(models.Container)
            query = self._add_container_type_filter(container_type, query)
            query = add_identity_filter(query, container_id)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.ContainerNotFound(container=container_id)

            # Read under the row lock, so no other write lands between
            # these and the update: a versioned notification reports the
            # state a container moved from.
            previous = {k: ref[k] for k in _PREVIOUS_FIELDS}
            # A writer that looked at the runtime and is writing what it
            # saw says which change of the record it started from. If the
            # record has changed since, somebody has written a later look
            # -- or an operation its result -- and this one is behind:
            # written, it put Running back over a container that had
            # stopped, and Restarting over one that had ended for good,
            # each then told as something the container had done
            # (production, 2026-12-11). Judged here, under the lock, and
            # not by holding a lock while the runtime is asked: the
            # runtime can take most of a minute to answer.
            if if_sequence is not ANY_SEQUENCE and \
                    (ref['sequence'] or 0) != (if_sequence or 0):
                ref.zun_previous = previous
                ref.zun_refused = True
                return ref
            # Numbered here, where the lock is: two writes cannot take the
            # same number, and the numbers go the way the writes went.
            if any(k in values and _moved(values[k], ref[k])
                   for k in _SEQUENCED_FIELDS):
                values = dict(values, sequence=(ref['sequence'] or 0) + 1)
            ref.update(values)
        ref.zun_previous = previous
        return ref

    def _add_volume_mappings_filters(self, query, filters):
        filter_names = ['project_id', 'user_id', 'volume_id',
                        'container_path', 'container_uuid']
        return self._add_filters(query, models.VolumeMapping, filters=filters,
                                 filter_names=filter_names)

    def list_volume_mappings(self, context, filters=None, limit=None,
                             marker=None, sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.VolumeMapping)
            query = query.join(models.Volume)
            query = self._add_project_filters(context, query)
            query = self._add_volume_filters(query, filters)
            query = self._add_volume_mappings_filters(query, filters)
            return _paginate_query(models.VolumeMapping, limit, marker,
                                   sort_key, sort_dir, query)

    def list_volume_mappings_of(self, context, container_uuids):
        """The mounts of the containers named, in one query.

        Each with what its volume says, read in the same query: read one
        by one afterwards, a volume deleted meanwhile -- with another
        container of the project -- failed the listing of all of them.
        """
        if not container_uuids:
            return []
        with _session_for_read() as session:
            query = session.query(
                models.VolumeMapping.container_uuid,
                models.VolumeMapping.container_path,
                models.VolumeMapping.read_only,
                models.Volume.volume_provider,
                models.Volume.cinder_volume_id,
                models.Volume.auto_remove).join(models.Volume)
            query = self._add_project_filters(context, query)
            query = query.filter(
                models.VolumeMapping.container_uuid.in_(container_uuids))
            query = query.order_by(models.VolumeMapping.id)
            return [dict(row._mapping) for row in query.all()]

    def is_volume_made_for_a_container(self, context, cinder_volume_id):
        """Whether a container has this volume as one made for it."""
        with _session_for_read() as session:
            query = session.query(models.VolumeMapping.id).join(
                models.Volume)
            query = self._add_project_filters(context, query)
            query = query.filter(
                models.Volume.cinder_volume_id == cinder_volume_id,
                models.Volume.auto_remove.is_(True))
            return query.first() is not None

    def list_volume_mappings_left(self, context, host):
        """Those `host` attached whose container has no record any more."""
        with _session_for_read() as session:
            held = session.query(models.Container.uuid)
            query = session.query(models.VolumeMapping).join(models.Volume)
            query = query.filter(
                models.Volume.host == host,
                models.Volume.connection_info.isnot(None),
                models.VolumeMapping.container_uuid.isnot(None),
                models.VolumeMapping.container_uuid.notin_(held))
            return query.all()

    def count_volume_mappings(self, context, **filters):
        with _session_for_read() as session:
            query = session.query(models.VolumeMapping)
            query = self._add_project_filters(context, query)
            query = self._add_volume_mappings_filters(query, filters)
            return query.count()

    @oslo_db_api.retry_on_deadlock
    def create_volume_mapping(self, context, values):
        with _session_for_write() as session:
            # ensure defaults are present for new volume_mappings
            if not values.get('uuid'):
                values['uuid'] = uuidutils.generate_uuid()

            volume_mapping = models.VolumeMapping()
            volume_mapping.update(values)
            try:
                session.add(volume_mapping)
                session.flush()
            except db_exc.DBDuplicateEntry:
                raise exception.VolumeMappingAlreadyExists(
                    field='UUID', value=values['uuid'])
            return volume_mapping

    def get_volume_mapping_by_uuid(self, context, volume_mapping_uuid):
        with _session_for_read() as session:
            query = session.query(models.VolumeMapping)
            query = self._add_project_filters(context, query)
            query = query.filter_by(uuid=volume_mapping_uuid)
            try:
                return query.one()
            except NoResultFound:
                raise exception.VolumeMappingNotFound(
                    volume_mapping=volume_mapping_uuid)

    @oslo_db_api.retry_on_deadlock
    def destroy_volume_mapping(self, context, volume_mapping_uuid):
        with _session_for_write() as session:
            query = session.query(models.VolumeMapping)
            query = add_identity_filter(query, volume_mapping_uuid)
            count = query.delete()
            if count != 1:
                raise exception.VolumeMappingNotFound(
                    volume_mapping_uuid)

    @oslo_db_api.retry_on_deadlock
    def update_volume_mapping(self, context, volume_mapping_uuid, values):
        # NOTE(dtantsur): this can lead to very strange errors
        if 'uuid' in values:
            msg = _("Cannot overwrite UUID for an existing VolumeMapping.")
            raise exception.InvalidParameterValue(err=msg)

        return self._do_update_volume_mapping(volume_mapping_uuid, values)

    @oslo_db_api.retry_on_deadlock
    def _do_update_volume_mapping(self, volume_mapping_uuid, values):
        with _session_for_write() as session:
            query = session.query(models.VolumeMapping)
            query = add_identity_filter(query, volume_mapping_uuid)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.VolumeMappingNotFound(
                    volume_mapping=volume_mapping_uuid)

            ref.update(values)
        return ref

    def _add_volume_filters(self, query, filters):
        filter_names = ['project_id', 'user_id', 'cinder_volume_id',
                        'volume_provider']
        return self._add_filters(query, models.Volume, filters=filters,
                                 filter_names=filter_names)

    @oslo_db_api.retry_on_deadlock
    def create_volume(self, context, values):
        with _session_for_write() as session:
            # ensure defaults are present for new volume_mappings
            if not values.get('uuid'):
                values['uuid'] = uuidutils.generate_uuid()

            volume = models.Volume()
            volume.update(values)
            try:
                session.add(volume)
                session.flush()
            except db_exc.DBDuplicateEntry:
                raise exception.VolumeAlreadyExists(field='UUID',
                                                    value=values['uuid'])
            return volume

    def get_volume_by_id(self, context, volume_id):
        with _session_for_read() as session:
            query = session.query(models.Volume)
            query = self._add_project_filters(context, query)
            query = query.filter_by(id=volume_id)
            try:
                return query.one()
            except NoResultFound:
                raise exception.VolumeNotFound(volume=volume_id)

    @oslo_db_api.retry_on_deadlock
    def destroy_volume(self, context, volume_uuid):
        with _session_for_write() as session:
            query = session.query(models.Volume)
            query = add_identity_filter(query, volume_uuid)
            count = query.delete()
            if count != 1:
                raise exception.VolumeNotFound(volume=volume_uuid)

    @oslo_db_api.retry_on_deadlock
    def update_volume(self, context, volume_uuid, values):
        # NOTE(dtantsur): this can lead to very strange errors
        if 'uuid' in values:
            msg = _("Cannot overwrite UUID for an existing Volume.")
            raise exception.InvalidParameterValue(err=msg)

        return self._do_update_volume(volume_uuid, values)

    @oslo_db_api.retry_on_deadlock
    def _do_update_volume(self, volume_uuid, values):
        with _session_for_write() as session:
            query = session.query(models.Volume)
            query = add_identity_filter(query, volume_uuid)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.VolumeNotFound(volume=volume_uuid)

            ref.update(values)
        return ref

    @oslo_db_api.retry_on_deadlock
    def destroy_zun_service(self, host, binary):
        with _session_for_write() as session:
            query = session.query(models.ZunService)
            query = query.filter_by(host=host, binary=binary)
            count = query.delete()
            if count != 1:
                raise exception.ZunServiceNotFound(host=host, binary=binary)

    @staticmethod
    def _moves_to_clean(session, hosts):
        """How many moves from each host have left something on it."""
        if not hosts:
            return {}
        rows = session.query(
            models.ContainerMove.source_host,
            func.count(models.ContainerMove.id)).filter(
                models.ContainerMove.source_host.in_(hosts),
                models.ContainerMove.source_cleaned == sa.false()).group_by(
                    models.ContainerMove.source_host).all()
        return dict(rows)

    def moves_to_clean(self, context, hosts):
        with _session_for_read() as session:
            return self._moves_to_clean(session, list(hosts))

    #: The states of a move that is over; any other is under way.
    MOVE_OVER = ('done', 'error', 'abandoned')

    @staticmethod
    def _move_dict(row):
        return {key: row[key] for key in (
            'uuid', 'resource_uuid', 'resource_type', 'project_id',
            'source_host', 'source_container_id', 'dest_host', 'status',
            'reason', 'detail', 'created_at', 'updated_at', 'finished_at',
            'source_cleaned')}

    @oslo_db_api.retry_on_deadlock
    def claim_move(self, context, resource_uuid, silent_for, became):
        """Take a container or capsule from its host, to be made elsewhere.

        One transaction, under the lock of its host's service record: the
        heartbeat writes that record too, so either the host was heard
        from first and this is refused, or this is first and the host,
        once heard from, finds the move and starts nothing of it.

        The host must have been forced down and silent for `silent_for`
        seconds, by the clock of the database. The record of what it ran
        as there is emptied: a host that comes back half way would
        otherwise pair its old container with it and call it its own.
        `became` are the values the container's row is given.

        Returns (the move, whether it was made now): asked again while a
        move is under way, that move is the answer.
        """
        with _session_for_write() as session:
            try:
                ref = session.query(models.Container).filter_by(
                    uuid=resource_uuid).with_for_update().one()
            except NoResultFound:
                raise exception.ContainerNotFound(container=resource_uuid)
            under_way = session.query(models.ContainerMove).filter_by(
                under_way=resource_uuid).first()
            if under_way is not None:
                return self._move_dict(under_way), False
            service = session.query(models.ZunService).filter_by(
                host=ref.host, binary='zun-compute').with_for_update().first()
            if service is None or service.fenced_at is None:
                raise exception.MoveHostNotFenced()
            now = session.query(_db_utcnow()).scalar()
            waited = timeutils.delta_seconds(service.fenced_at, now)
            if waited < silent_for:
                raise exception.MoveFencedTooRecent(
                    retry_after=math.ceil(silent_for - waited))
            move = models.ContainerMove(
                uuid=uuidutils.generate_uuid(),
                resource_uuid=resource_uuid,
                resource_type=('capsule'
                               if ref.container_type == consts.TYPE_CAPSULE
                               else 'container'),
                project_id=ref.project_id, source_host=ref.host,
                source_container_id=ref.container_id, status='claimed',
                under_way=resource_uuid, updated_at=now)
            session.add(move)
            ref.update(dict(became, container_id=None))
            session.flush()
            session.refresh(move)
            return self._move_dict(move), True

    def taken_from(self, context, host, uuids=None):
        """Which containers and capsules are being moved off this host.

        Their rows name the host until another has them, and the host must
        not read that as theirs being its own.
        """
        with _session_for_read() as session:
            query = session.query(models.ContainerMove.resource_uuid).filter(
                models.ContainerMove.under_way.isnot(None),
                models.ContainerMove.source_host == host)
            if uuids is not None:
                uuids = sorted(set(uuids))
                if not uuids:
                    return set()
                query = query.filter(
                    models.ContainerMove.resource_uuid.in_(uuids))
            return {uuid for uuid, in query}

    def get_move(self, context, move_uuid):
        with _session_for_read() as session:
            row = session.query(models.ContainerMove).filter_by(
                uuid=move_uuid).first()
            if row is None:
                raise exception.MoveNotFound(resource=move_uuid)
            return self._move_dict(row)

    def move_under_way(self, context, resource_uuid):
        """The move of it that is under way, or None."""
        with _session_for_read() as session:
            row = session.query(models.ContainerMove).filter_by(
                under_way=resource_uuid).first()
            return self._move_dict(row) if row is not None else None

    def last_move(self, context, resource_uuid):
        """The move of it that was taken on last, or None."""
        with _session_for_read() as session:
            row = session.query(models.ContainerMove).filter_by(
                resource_uuid=resource_uuid).order_by(
                    desc(models.ContainerMove.id)).first()
            return self._move_dict(row) if row is not None else None

    def last_moves(self, context, uuids):
        """{uuid: the move taken on last} of those of these ever moved."""
        uuids = sorted(set(uuids))
        if not uuids:
            return {}
        found = {}
        with _session_for_read() as session:
            rows = session.query(models.ContainerMove).filter(
                models.ContainerMove.resource_uuid.in_(uuids)).order_by(
                    models.ContainerMove.id)
            for row in rows:
                found[row.resource_uuid] = self._move_dict(row)
        return found

    def list_moves(self, context, filters=None, limit=None, marker=None,
                   sort_key=None, sort_dir=None):
        filters = filters or {}
        with _session_for_read() as session:
            query = session.query(models.ContainerMove)
            for name in ('source_host', 'dest_host', 'resource_type',
                         'resource_uuid'):
                if filters.get(name) is not None:
                    query = query.filter(
                        getattr(models.ContainerMove, name) == filters[name])
            if filters.get('status'):
                query = query.filter(
                    models.ContainerMove.status.in_(list(filters['status'])))
            marker_row = None
            if marker:
                marker_row = session.query(models.ContainerMove).filter_by(
                    uuid=marker).first()
                if marker_row is None:
                    raise exception.MoveNotFound(resource=marker)
            rows = _paginate_query(
                models.ContainerMove, limit, marker_row,
                sort_key or 'created_at', sort_dir or 'asc', query)
            return [self._move_dict(row) for row in rows]

    @oslo_db_api.retry_on_deadlock
    def update_move(self, context, move_uuid, values, only_from=None):
        """Write a move's progress; ended, it is no longer under way.

        only_from: the states it may be in for this to be written. A move
        that is elsewhere by then was taken on by another, and the answer
        is None.
        """
        with _session_for_write() as session:
            row = session.query(models.ContainerMove).filter_by(
                uuid=move_uuid).with_for_update().first()
            if row is None:
                raise exception.MoveNotFound(resource=move_uuid)
            if only_from is not None and row.status not in only_from:
                return None
            row.update(values)
            # By the one clock all who drive it share (see lease_move).
            row.updated_at = session.query(_db_utcnow()).scalar()
            if row.status in self.MOVE_OVER:
                row.under_way = None
                if row.finished_at is None:
                    row.finished_at = session.query(_db_utcnow()).scalar()
            session.flush()
            session.refresh(row)
            return self._move_dict(row)

    @oslo_db_api.retry_on_deadlock
    def lease_move(self, context, move_uuid, status, idle_for):
        """Take a move on from where another left it, if it was left.

        The one who drives a move writes to it at every step. Found in
        `status` and not written to for `idle_for` seconds, by the clock
        of the database, it was left; it is marked as written to now, and
        returned. Otherwise None: someone is at it.
        """
        with _session_for_write() as session:
            row = session.query(models.ContainerMove).filter_by(
                uuid=move_uuid).with_for_update().first()
            if row is None:
                raise exception.MoveNotFound(resource=move_uuid)
            now = session.query(_db_utcnow()).scalar()
            last = row.updated_at or row.created_at
            if row.status != status or (
                    last is not None and
                    timeutils.delta_seconds(last, now) < idle_for):
                return None
            row.updated_at = now
            session.flush()
            session.refresh(row)
            return self._move_dict(row)

    def host_silent_for(self, context, host):
        """Seconds since a host was forced down with nothing heard since.

        None for a host that is not forced down, or was heard from.
        """
        with _session_for_read() as session:
            fenced_at = session.query(models.ZunService.fenced_at).filter_by(
                host=host, binary='zun-compute').scalar()
            if fenced_at is None:
                return None
            now = session.query(_db_utcnow()).scalar()
            return timeutils.delta_seconds(fenced_at, now)

    def hosts_known_to_be_off(self, context, silent_for):
        """The hosts forced down and not heard from for `silent_for` s.

        One query that as a rule finds nothing: asked by every host, it
        must not cost what reading every host's record does.
        """
        with _session_for_read() as session:
            now = session.query(_db_utcnow()).scalar()
            rows = session.query(
                models.ZunService.host, models.ZunService.fenced_at).filter(
                    models.ZunService.binary == 'zun-compute',
                    models.ZunService.fenced_at.isnot(None))
            return [host for host, fenced_at in rows
                    if timeutils.delta_seconds(fenced_at, now) >= silent_for]

    def moves_left_on(self, context, host):
        with _session_for_read() as session:
            return [row.id for row in session.query(
                models.ContainerMove.id).filter(
                    models.ContainerMove.source_host == host,
                    models.ContainerMove.source_cleaned == sa.false())]

    @oslo_db_api.retry_on_deadlock
    def keep_move_volumes(self, context, move_uuid, volumes):
        """Add to what the host a move was from had connected.

        Added to, never written over: a second try at letting them go
        finds none connected, and what the first wrote is still to be
        looked for on the host.
        """
        with _session_for_write() as session:
            row = session.query(models.ContainerMove).filter_by(
                uuid=move_uuid).with_for_update().first()
            if row is None:
                raise exception.MoveNotFound(resource=move_uuid)
            kept = list(row.source_volumes or [])
            known = {one.get('volume') for one in kept}
            for one in volumes:
                if one['volume'] not in known:
                    known.add(one['volume'])
                    kept.append(one)
            row.source_volumes = kept

    def volumes_of_moves(self, context, ids):
        if not ids:
            return []
        with _session_for_read() as session:
            rows = session.query(models.ContainerMove.source_volumes).filter(
                models.ContainerMove.id.in_(list(ids))).order_by(
                    models.ContainerMove.id).all()
            return [one for row in rows for one in (row[0] or [])]

    @oslo_db_api.retry_on_deadlock
    def moves_cleaned(self, context, ids):
        if not ids:
            return
        with _session_for_write() as session:
            session.query(models.ContainerMove).filter(
                models.ContainerMove.id.in_(list(ids))).update(
                    {'source_cleaned': True}, synchronize_session=False)

    @oslo_db_api.retry_on_deadlock
    def update_zun_service(self, host, binary, values, if_cleaned=False):
        with _session_for_write() as session:
            query = session.query(models.ZunService)
            query = query.filter_by(host=host, binary=binary)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.ZunServiceNotFound(host=host, binary=binary)

            if 'report_count' in values:
                if values['report_count'] > ref.report_count:
                    # By the database's clock, which is the one it is
                    # read by: not this host's, and not the reader's.
                    ref.last_seen_up = _db_utcnow()

            if if_cleaned:
                # Asked to let the host back only if it is clean, and the
                # asking and the letting are one: read apart, a host forced
                # down again in between would be let back all the same.
                left = self._moves_to_clean(session, [host]).get(host, 0)
                if ref.fenced_at is not None or not ref.cleaned or left:
                    raise exception.HostNotClean(
                        host=host,
                        why=('it is forced down and silent'
                             if ref.fenced_at is not None else
                             'it has not said that it is clean'
                             if not ref.cleaned else
                             '%d move(s) from it are not cleaned up' % left))
            ref.update(values)
            if values.get('forced_down'):
                # Whatever it said before it was forced down, and said
                # again: it has been away since.
                ref.cleaned = False
            # Here, under the row's lock: a heartbeat and a forced_down
            # come from two processes, and the last one counts.
            if 'report_count' in values or (
                    'forced_down' in values and not values['forced_down']):
                ref.fenced_at = None
            elif 'forced_down' in values and ref.fenced_at is None:
                # Said again, it is silent since the first time.
                ref.fenced_at = _db_utcnow()
                session.flush()
                session.refresh(ref)
        return ref

    def get_db_utcnow(self):
        with _session_for_read() as session:
            return session.query(_db_utcnow()).scalar()

    def get_zun_service(self, host, binary):
        with _session_for_read() as session:
            query = session.query(models.ZunService)
            query = query.filter_by(host=host, binary=binary)
            try:
                return query.one()
            except NoResultFound:
                return None

    @oslo_db_api.retry_on_deadlock
    def create_zun_service(self, values):
        with _session_for_write() as session:
            zun_service = models.ZunService()
            zun_service.update(values)
            try:
                session.add(zun_service)
                session.flush()
            except db_exc.DBDuplicateEntry:
                raise exception.ZunServiceAlreadyExists(
                    host=zun_service.host, binary=zun_service.binary)
            return zun_service

    def _add_zun_service_filters(self, query, filters):
        filter_names = ['disabled', 'host', 'binary', 'project_id', 'user_id']
        return self._add_filters(query, models.ZunService, filters=filters,
                                 filter_names=filter_names)

    def list_zun_services(self, filters=None, limit=None, marker=None,
                          sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.ZunService)
            if filters:
                query = self._add_zun_service_filters(query, filters)

            return _paginate_query(models.ZunService, limit, marker,
                                   sort_key, sort_dir, query)

    def list_zun_services_by_hosts(self, binary, hosts):
        with _session_for_read() as session:
            query = session.query(models.ZunService)
            return query.filter_by(binary=binary).filter(
                models.ZunService.host.in_(hosts)).all()

    def list_zun_services_by_binary(self, binary):
        with _session_for_read() as session:
            query = session.query(models.ZunService)
            query = query.filter_by(binary=binary)
            return _paginate_query(models.ZunService, query=query)

    @oslo_db_api.retry_on_deadlock
    def destroy_image(self, context, uuid):
        with _session_for_write() as session:
            query = session.query(models.Image)
            query = add_identity_filter(query, uuid)
            count = query.delete()
            if count != 1:
                raise exception.ImageNotFound(image=uuid)

    @oslo_db_api.retry_on_deadlock
    def pull_image(self, context, values):
        with _session_for_write() as session:
            # ensure defaults are present for new images
            if not values.get('uuid'):
                values['uuid'] = uuidutils.generate_uuid()
            image = models.Image()
            image.update(values)
            try:
                session.add(image)
                session.flush()
            except db_exc.DBDuplicateEntry:
                raise exception.ImageAlreadyExists(tag=values['tag'],
                                                   repo=values['repo'])
            return image

    @oslo_db_api.retry_on_deadlock
    def update_image(self, image_id, values):
        # NOTE(dtantsur): this can lead to very strange errors
        if 'uuid' in values:
            msg = _("Cannot overwrite UUID for an existing Image.")
            raise exception.InvalidParameterValue(err=msg)
        return self._do_update_image(image_id, values)

    @oslo_db_api.retry_on_deadlock
    def _do_update_image(self, image_id, values):
        with _session_for_write() as session:
            query = session.query(models.Image)
            query = add_identity_filter(query, image_id)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.ImageNotFound(image=image_id)

            ref.update(values)
        return ref

    def _add_image_filters(self, query, filters):
        filter_names = ['repo', 'project_id', 'user_id', 'size']
        return self._add_filters(query, models.Image, filters=filters,
                                 filter_names=filter_names)

    def list_images(self, context, filters=None, limit=None, marker=None,
                    sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.Image)
            query = self._add_project_filters(context, query)
            query = self._add_image_filters(query, filters)
            return _paginate_query(models.Image, limit, marker, sort_key,
                                   sort_dir, query)

    def get_image_by_id(self, context, image_id):
        with _session_for_read() as session:
            query = session.query(models.Image)
            query = self._add_project_filters(context, query)
            query = query.filter_by(id=image_id)
            try:
                return query.one()
            except NoResultFound:
                raise exception.ImageNotFound(image=image_id)

    def get_image_by_uuid(self, context, image_uuid):
        with _session_for_read() as session:
            query = session.query(models.Image)
            query = self._add_project_filters(context, query)
            query = query.filter_by(uuid=image_uuid)
            try:
                return query.one()
            except NoResultFound:
                raise exception.ImageNotFound(image=image_uuid)

    def _add_resource_providers_filters(self, query, filters):
        filter_names = ['name', 'root_provider', 'parent_provider', 'can_host']
        return self._add_filters(query, models.ResourceProvider,
                                 filters=filters,
                                 filter_names=filter_names)

    def list_resource_providers(self, context, filters=None, limit=None,
                                marker=None, sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.ResourceProvider)
            query = self._add_resource_providers_filters(query, filters)
            return _paginate_query(models.ResourceProvider, limit, marker,
                                   sort_key, sort_dir, query)

    @oslo_db_api.retry_on_deadlock
    def create_resource_provider(self, context, values):
        with _session_for_write() as session:
            # ensure defaults are present for new resource providers
            if not values.get('uuid'):
                values['uuid'] = uuidutils.generate_uuid()

            resource_provider = models.ResourceProvider()
            resource_provider.update(values)
            try:
                session.add(resource_provider)
                session.flush()
            except db_exc.DBDuplicateEntry:
                raise exception.ResourceProviderAlreadyExists(
                    field='UUID', value=values['uuid'])
            return resource_provider

    def get_resource_provider(self, context, provider_ident):
        if uuidutils.is_uuid_like(provider_ident):
            return self._get_resource_provider_by_uuid(context, provider_ident)
        else:
            return self._get_resource_provider_by_name(context, provider_ident)

    def _get_resource_provider_by_uuid(self, context, provider_uuid):
        with _session_for_read() as session:
            query = session.query(models.ResourceProvider)
            query = query.filter_by(uuid=provider_uuid)
            try:
                return query.one()
            except NoResultFound:
                raise exception.ResourceProviderNotFound(
                    resource_provider=provider_uuid)

    def _get_resource_provider_by_name(self, context, provider_name):
        with _session_for_read() as session:
            query = session.query(models.ResourceProvider)
            query = query.filter_by(name=provider_name)
            try:
                return query.one()
            except NoResultFound:
                raise exception.ResourceProviderNotFound(
                    resource_provider=provider_name)
            except MultipleResultsFound:
                raise exception.Conflict('Multiple resource providers exist '
                                         'with same name. Please use the uuid '
                                         'instead.')

    @oslo_db_api.retry_on_deadlock
    def destroy_resource_provider(self, context, provider_id):
        with _session_for_write() as session:
            query = session.query(models.ResourceProvider)
            query = add_identity_filter(query, provider_id)
            count = query.delete()
            if count != 1:
                raise exception.ResourceProviderNotFound(
                    resource_provider=provider_id)

    @oslo_db_api.retry_on_deadlock
    def update_resource_provider(self, context, provider_id, values):
        if 'uuid' in values:
            msg = _("Cannot overwrite UUID for an existing ResourceProvider.")
            raise exception.InvalidParameterValue(err=msg)

        return self._do_update_resource_provider(provider_id, values)

    @oslo_db_api.retry_on_deadlock
    def _do_update_resource_provider(self, provider_id, values):
        with _session_for_write() as session:
            query = session.query(models.ResourceProvider)
            query = add_identity_filter(query, provider_id)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.ResourceProviderNotFound(
                    resource_provider=provider_id)

            ref.update(values)
        return ref

    def list_resource_classes(self, context, limit=None, marker=None,
                              sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.ResourceClass)
            return _paginate_query(models.ResourceClass, limit, marker,
                                   sort_key, sort_dir, query)

    @oslo_db_api.retry_on_deadlock
    def create_resource_class(self, context, values):
        with _session_for_write() as session:
            resource = models.ResourceClass()
            resource.update(values)
            try:
                session.add(resource)
                session.flush()
            except db_exc.DBDuplicateEntry:
                raise exception.ResourceClassAlreadyExists(
                    field='uuid', value=values['uuid'])
            return resource

    def get_resource_class(self, context, resource_ident):
        if uuidutils.is_uuid_like(resource_ident):
            return self._get_resource_class_by_uuid(context, resource_ident)
        else:
            return self._get_resource_class_by_name(context, resource_ident)

    def _get_resource_class_by_uuid(self, context, resource_uuid):
        with _session_for_read() as session:
            query = session.query(models.ResourceClass)
            query = query.filter_by(uuid=resource_uuid)
            try:
                return query.one()
            except NoResultFound:
                raise exception.ResourceClassNotFound(
                    resource_class=resource_uuid)

    def _get_resource_class_by_name(self, context, resource_name):
        with _session_for_read() as session:
            query = session.query(models.ResourceClass)
            query = query.filter_by(name=resource_name)
            try:
                return query.one()
            except NoResultFound:
                raise exception.ResourceClassNotFound(
                    resource_class=resource_name)

    @oslo_db_api.retry_on_deadlock
    def destroy_resource_class(self, context, resource_id):
        with _session_for_write() as session:
            query = session.query(models.ResourceClass)
            count = query.delete()
            if count != 1:
                raise exception.ResourceClassNotFound(
                    resource_class=str(resource_id))

    @oslo_db_api.retry_on_deadlock
    def update_resource_class(self, context, resource_id, values):
        with _session_for_write() as session:
            query = session.query(models.ResourceClass)
            query = query.filter_by(id=resource_id)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.ResourceClassNotFound(
                    resource_class=resource_id)

            ref.update(values)
        return ref

    def _add_inventories_filters(self, query, filters):
        filter_names = ['resource_provider_id', 'resource_class_id', 'total',
                        'reserved', 'min_unit', 'max_unit', 'step_size',
                        'allocation_ratio', 'is_nested']
        return self._add_filters(query, models.Inventory, filters=filters,
                                 filter_names=filter_names)

    def list_inventories(self, context, filters=None, limit=None,
                         marker=None, sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.Inventory)
            query = self._add_inventories_filters(query, filters)
            query = query.join(models.Inventory.resource_provider)
            query = query.options(
                contains_eager(models.Inventory.resource_provider))
            return _paginate_query(models.Inventory, limit, marker,
                                   sort_key, sort_dir, query)

    @oslo_db_api.retry_on_deadlock
    def create_inventory(self, context, provider_id, values):
        with _session_for_write() as session:
            values['resource_provider_id'] = provider_id
            inventory = models.Inventory()
            inventory.update(values)
            try:
                session.add(inventory)
                session.flush()
            except db_exc.DBDuplicateEntry as e:
                fields = {c: values[c] for c in e.columns}
                raise exception.UniqueConstraintViolated(fields=fields)
            return inventory

    def get_inventory(self, context, inventory_id):
        with _session_for_read() as session:
            query = session.query(models.Inventory)
            query = query.join(models.Inventory.resource_provider)
            query = query.options(
                contains_eager(models.Inventory.resource_provider))
            query = query.filter_by(id=inventory_id)
            try:
                return query.one()
            except NoResultFound:
                raise exception.InventoryNotFound(inventory=inventory_id)

    @oslo_db_api.retry_on_deadlock
    def destroy_inventory(self, context, inventory_id):
        with _session_for_write() as session:
            query = session.query(models.Inventory)
            query = query.filter_by(id=inventory_id)
            count = query.delete()
            if count != 1:
                raise exception.InventoryNotFound(inventory=inventory_id)

    @oslo_db_api.retry_on_deadlock
    def update_inventory(self, context, inventory_id, values):
        with _session_for_write() as session:
            query = session.query(models.Inventory)
            query = query.filter_by(id=inventory_id)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.InventoryNotFound(inventory=inventory_id)

            ref.update(values)
        return ref

    def _add_allocations_filters(self, query, filters):
        filter_names = ['resource_provider_id', 'resource_class_id',
                        'consumer_id', 'used', 'is_nested']
        return self._add_filters(query, models.Allocation, filters=filters,
                                 filter_names=filter_names)

    def list_allocations(self, context, filters=None, limit=None,
                         marker=None, sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.Allocation)
            query = self._add_allocations_filters(query, filters)
            query = query.join(models.Allocation.resource_provider)
            query = query.options(
                contains_eager(models.Allocation.resource_provider))
            return _paginate_query(models.Allocation, limit, marker,
                                   sort_key, sort_dir, query)

    @oslo_db_api.retry_on_deadlock
    def create_allocation(self, context, values):
        with _session_for_write() as session:
            allocation = models.Allocation()
            allocation.update(values)
            try:
                session.add(allocation)
                session.flush()
            except db_exc.DBDuplicateEntry as e:
                fields = {c: values[c] for c in e.columns}
                raise exception.UniqueConstraintViolated(fields=fields)
            return allocation

    def get_allocation(self, context, allocation_id):
        with _session_for_read() as session:
            query = session.query(models.Allocation)
            query = query.join(models.Allocation.resource_provider)
            query = query.options(
                contains_eager(models.Allocation.resource_provider))
            query = query.filter_by(id=allocation_id)
            try:
                return query.one()
            except NoResultFound:
                raise exception.AllocationNotFound(allocation=allocation_id)

    @oslo_db_api.retry_on_deadlock
    def destroy_allocation(self, context, allocation_id):
        with _session_for_write() as session:
            query = session.query(models.Allocation)
            query = query.filter_by(id=allocation_id)
            count = query.delete()
            if count != 1:
                raise exception.AllocationNotFound(allocation=allocation_id)

    @oslo_db_api.retry_on_deadlock
    def update_allocation(self, context, allocation_id, values):
        with _session_for_write() as session:
            query = session.query(models.Allocation)
            query = query.filter_by(id=allocation_id)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.AllocationNotFound(allocation=allocation_id)

            ref.update(values)
        return ref

    def _add_compute_nodes_filters(self, query, filters):
        filter_names = ['hostname', 'rp_uuid']
        return self._add_filters(query, models.ComputeNode, filters=filters,
                                 filter_names=filter_names)

    def list_compute_nodes(self, context, filters=None, limit=None,
                           marker=None, sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.ComputeNode)
            query = self._add_compute_nodes_filters(query, filters)
            return _paginate_query(models.ComputeNode, limit, marker,
                                   sort_key, sort_dir, query,
                                   default_sort_key='uuid')

    @oslo_db_api.retry_on_deadlock
    def create_compute_node(self, context, values):
        with _session_for_write() as session:
            # ensure defaults are present for new compute nodes
            if not values.get('uuid'):
                values['uuid'] = uuidutils.generate_uuid()
            if not values.get('rp_uuid'):
                values['rp_uuid'] = values['uuid']

            compute_node = models.ComputeNode()
            compute_node.update(values)
            try:
                session.add(compute_node)
                session.flush()
            except db_exc.DBDuplicateEntry:
                raise exception.ComputeNodeAlreadyExists(
                    field='UUID', value=values['uuid'])
            return compute_node

    def get_compute_node(self, context, node_uuid):
        with _session_for_read() as session:
            query = session.query(models.ComputeNode)
            query = query.filter_by(uuid=node_uuid)
            try:
                return query.one()
            except NoResultFound:
                raise exception.ComputeNodeNotFound(
                    compute_node=node_uuid)

    def get_compute_node_by_hostname(self, context, hostname):
        with _session_for_read() as session:
            query = session.query(models.ComputeNode)
            query = query.filter_by(hostname=hostname)
            try:
                return query.one()
            except NoResultFound:
                raise exception.ComputeNodeNotFound(
                    compute_node=hostname)
            except MultipleResultsFound:
                raise exception.Conflict('Multiple compute nodes exist with '
                                         'same hostname. Please use the uuid '
                                         'instead.')

    @oslo_db_api.retry_on_deadlock
    def destroy_compute_node(self, context, node_uuid):
        with _session_for_write() as session:
            query = session.query(models.ComputeNode)
            query = query.filter_by(uuid=node_uuid)
            count = query.delete()
            if count != 1:
                raise exception.ComputeNodeNotFound(
                    compute_node=node_uuid)

    @oslo_db_api.retry_on_deadlock
    def update_compute_node(self, context, node_uuid, values):
        if 'uuid' in values:
            msg = _("Cannot overwrite UUID for an existing ComputeNode.")
            raise exception.InvalidParameterValue(err=msg)

        return self._do_update_compute_node(node_uuid, values)

    @oslo_db_api.retry_on_deadlock
    def _do_update_compute_node(self, node_uuid, values):
        with _session_for_write() as session:
            query = session.query(models.ComputeNode)
            query = query.filter_by(uuid=node_uuid)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.ComputeNodeNotFound(
                    compute_node=node_uuid)

            ref.update(values)
        return ref

    def get_pci_device_by_addr(self, node_id, dev_addr):
        with _session_for_read() as session:
            pci_dev_ref = session.query(models.PciDevice).\
                filter_by(compute_node_uuid=node_id).\
                filter_by(address=dev_addr).\
                first()
            if not pci_dev_ref:
                raise exception.PciDeviceNotFound(node_id=node_id,
                                                  address=dev_addr)
            return pci_dev_ref

    def get_pci_device_by_id(self, id):
        with _session_for_read() as session:
            pci_dev_ref = session.query(models.PciDevice).\
                filter_by(id=id).\
                first()
            if not pci_dev_ref:
                raise exception.PciDeviceNotFoundById(id=id)
            return pci_dev_ref

    def get_all_pci_device_by_node(self, node_id):
        with _session_for_read() as session:
            return session.query(models.PciDevice).\
                filter_by(compute_node_uuid=node_id).\
                all()

    def get_all_pci_device_by_parent_addr(self, node_id, parent_addr):
        with _session_for_read() as session:
            return session.query(models.PciDevice).\
                filter_by(compute_node_uuid=node_id).\
                filter_by(parent_addr=parent_addr).\
                all()

    def get_all_pci_device_by_container_uuid(self, container_uuid):
        with _session_for_read() as session:
            return session.query(models.PciDevice).\
                filter_by(status=consts.ALLOCATED).\
                filter_by(container_uuid=container_uuid).\
                all()

    @oslo_db_api.retry_on_deadlock
    def destroy_pci_device(self, node_id, address):
        with _session_for_write() as session:
            query = session.query(models.PciDevice).\
                filter_by(compute_node_uuid=node_id).\
                filter_by(address=address)
            count = query.delete()
            if count != 1:
                raise exception.PciDeviceNotFound(node_id=node_id,
                                                  address=address)

    @oslo_db_api.retry_on_deadlock
    def update_pci_device(self, node_id, address, values):
        with _session_for_write() as session:
            query = session.query(models.PciDevice).\
                filter_by(compute_node_uuid=node_id).\
                filter_by(address=address)
            if query.update(values) == 0:
                device = models.PciDevice()
                device.update(values)
                session.add(device)
                session.flush()
            return query.one()

    @oslo_db_api.retry_on_deadlock
    def action_start(self, context, values):
        with _session_for_write() as session:
            action = models.ContainerAction()
            action.update(values)
            session.add(action)
            session.flush()
            return action

    @oslo_db_api.retry_on_deadlock
    def action_finish(self, context, values):
        with _session_for_write() as session:
            query = session.query(models.ContainerAction).\
                filter_by(container_uuid=values['container_uuid']).\
                filter_by(request_id=values['request_id']).\
                filter_by(action=values['action'])
            if query.update(values) != 1:
                # As in action_event_start: an operation zun-compute resumes
                # after a restart runs under a request id of its own, not
                # the one its action was recorded with. Finish the latest
                # action of that name on the container.
                if context.project_id:
                    raise exception.ContainerActionNotFound(
                        request_id=values['request_id'],
                        container_uuid=values['container_uuid'])
                action = session.query(models.ContainerAction).\
                    filter_by(container_uuid=values['container_uuid']).\
                    filter_by(action=values['action']).\
                    order_by(desc("created_at"), desc("id")).\
                    first()
                if not action:
                    raise exception.ContainerActionNotFound(
                        request_id=values['request_id'],
                        container_uuid=values['container_uuid'])
                values = dict(values)
                values.pop('request_id', None)
                action.update(values)
                session.flush()
                return action
            return query.one()

    def actions_get(self, context, container_uuid):
        """Get all container actions for the provided uuid."""
        with _session_for_read() as session:
            query = session.query(models.ContainerAction).\
                filter_by(container_uuid=container_uuid)
            actions = _paginate_query(models.ContainerAction, sort_dir='desc',
                                      sort_key='created_at', query=query)

            return actions

    def action_get_by_request_id(self, context, container_uuid, request_id):
        """Get the action by request_id and given container."""
        action = self._action_get_by_request_id(context, container_uuid,
                                                request_id)
        return action

    def _action_get_by_request_id(self, context, container_uuid, request_id):
        with _session_for_read() as session:
            result = session.query(models.ContainerAction).\
                filter_by(container_uuid=container_uuid).\
                filter_by(request_id=request_id).\
                first()
            return result

    def _action_get_last_created_by_container_uuid(self, context,
                                                   container_uuid):
        with _session_for_read() as session:
            result = session.query(models.ContainerAction).\
                filter_by(container_uuid=container_uuid).\
                order_by(desc("created_at"), desc("id")).\
                first()
            return result

    @oslo_db_api.retry_on_deadlock
    def action_event_start(self, context, values):
        """Start an event on a container action."""
        with _session_for_write() as session:
            action = self._action_get_by_request_id(context,
                                                    values['container_uuid'],
                                                    values['request_id'])

            # When zun-compute restarts, the request_id was different with
            # request_id recorded in ContainerAction, so we can't get the
            # original recode according to request_id. Try to get the last
            # created action so that init_container can continue to finish
            # the recovery action.
            if not action and not context.project_id:
                action = self._action_get_last_created_by_container_uuid(
                    context, values['container_uuid'])

            if not action:
                raise exception.ContainerActionNotFound(
                    request_id=values['request_id'],
                    container_uuid=values['container_uuid'])

            values['action_id'] = action['id']

            event = models.ContainerActionEvent()
            event.update(values)
            session.add(event)
            session.flush()

            return event

    @oslo_db_api.retry_on_deadlock
    def action_event_finish(self, context, values):
        """Finish an event on a container action."""
        with _session_for_write() as session:
            action = self._action_get_by_request_id(context,
                                                    values['container_uuid'],
                                                    values['request_id'])

            # When zun-compute restarts, the request_id was different with
            # request_id recorded in ContainerAction, so we can't get the
            # original recode according to request_id. Try to get the last
            # created action so that init_container can continue to finish
            # the recovery action.
            if not action and not context.project_id:
                action = self._action_get_last_created_by_container_uuid(
                    context, values['container_uuid'])

            if not action:
                raise exception.ContainerActionNotFound(
                    request_id=values['request_id'],
                    container_uuid=values['container_uuid'])

            event = session.query(models.ContainerActionEvent).\
                filter_by(action_id=action['id']).\
                filter_by(event=values['event']).\
                first()

            if not event:
                raise exception.ContainerActionEventNotFound(
                    action_id=action['id'], event=values['event'])

            event.update(values)
            session.add(event)
            session.flush()

            return event

    def action_events_get(self, context, action_id):
        with _session_for_read() as session:
            query = session.query(models.ContainerActionEvent).\
                filter_by(action_id=action_id)
            events = _paginate_query(models.ContainerActionEvent,
                                     sort_dir='desc',
                                     sort_key='created_at', query=query)
            return events

    @oslo_db_api.retry_on_deadlock
    def quota_create(self, context, project_id, resource, limit):
        quota_ref = models.Quota()
        quota_ref.project_id = project_id
        quota_ref.resource = resource
        quota_ref.hard_limit = limit
        with _session_for_write() as session:
            try:
                session.add(quota_ref)
                session.flush()
            except db_exc.DBDuplicateEntry:
                raise exception.QuotaAlreadyExists(project_id=project_id,
                                                   resource=resource)
            return quota_ref

    def quota_get(self, context, project_id, resource):
        with _session_for_read() as session:
            query = session.query(models.Quota).\
                filter_by(project_id=project_id).\
                filter_by(resource=resource)
            result = query.first()
            if not result:
                raise exception.ProjectQuotaNotFound(project_id=project_id)
        return result

    def quota_get_all_by_project(self, context, project_id):
        with _session_for_read() as session:
            rows = session.query(models.Quota).\
                filter_by(project_id=project_id).\
                all()
            result = {'project_id': project_id}
            for row in rows:
                result[row.resource] = row.hard_limit

        return result

    @oslo_db_api.retry_on_deadlock
    def quota_update(self, context, project_id, resource, limit):
        with _session_for_write() as session:
            query = session.query(models.Quota).\
                filter_by(project_id=project_id).\
                filter_by(resource=resource)

            result = query.update({'hard_limit': limit})
            if not result:
                raise exception.ProjectQuotaNotFound(project_id=project_id)

    @oslo_db_api.retry_on_deadlock
    def quota_destroy(self, context, project_id, resource):
        with _session_for_write() as session:
            query = session.query(models.Quota).\
                filter_by(project_id=project_id).\
                filter_by(resource=resource)
            query.delete()

    @oslo_db_api.retry_on_deadlock
    def quota_destroy_all_by_project(self, context, project_id):
        with _session_for_write() as session:
            session.query(models.Quota).\
                filter_by(project_id=project_id).\
                delete()

            session.query(models.QuotaUsage).\
                filter_by(project_id=project_id).\
                delete()

    @oslo_db_api.retry_on_deadlock
    def quota_class_create(self, context, class_name, resource, limit):
        quota_class_ref = models.QuotaClass()
        quota_class_ref.class_name = class_name
        quota_class_ref.resource = resource
        quota_class_ref.hard_limit = limit
        with _session_for_write() as session:
            session.add(quota_class_ref)
            session.flush()
        return quota_class_ref

    def quota_class_get(self, context, class_name, resource):
        with _session_for_read() as session:
            result = session.query(models.QuotaClass).\
                filter_by(class_name=class_name).\
                filter_by(resource=resource).\
                first()

        if not result:
            raise exception.QuotaClassNotFound(class_name=class_name)
        return result

    def quota_class_get_default(self, context):
        with _session_for_read() as session:
            rows = session.query(models.QuotaClass).\
                filter_by(class_name=consts.DEFAULT_QUOTA_CLASS_NAME).\
                all()

            result = {'class_name': consts.DEFAULT_QUOTA_CLASS_NAME}
            for row in rows:
                result[row.resource] = row.hard_limit

        return result

    def quota_class_get_all_by_name(self, context, class_name):
        with _session_for_read() as session:
            rows = session.query(models.QuotaClass).\
                filter_by(class_name=class_name).\
                all()

            result = {'class_name': class_name}
            for row in rows:
                result[row.resource] = row.hard_limit

        return result

    @oslo_db_api.retry_on_deadlock
    def quota_class_update(self, context, class_name, resource, limit):
        with _session_for_write() as session:
            result = session.query(models.QuotaClass).\
                filter_by(class_name=class_name).\
                filter_by(resource=resource).\
                update({'hard_limit': limit})

            if not result:
                raise exception.QuotaClassNotFound(class_name=class_name)

    def quota_usage_get_all_by_project(self, context, project_id):
        with _session_for_read() as session:
            rows = session.query(models.QuotaUsage).\
                filter_by(project_id=project_id).\
                all()

            result = {'project_id': project_id}
            for row in rows:
                result[row.resource] = dict(in_use=row.in_use,
                                            reserved=row.reserved)

            return result

    def _add_networks_filters(self, query, filters):
        filter_names = ['name', 'neutron_net_id', 'project_id', 'user_id',
                        'host']
        return self._add_filters(query, models.Network, filters=filters,
                                 filter_names=filter_names)

    def list_networks(self, context, filters=None, limit=None,
                      marker=None, sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.Network)
            query = self._add_project_filters(context, query)
            query = self._add_networks_filters(query, filters)
            return _paginate_query(models.Network, limit, marker,
                                   sort_key, sort_dir, query)

    @oslo_db_api.retry_on_deadlock
    def create_network(self, context, values):
        # ensure defaults are present for new networks
        with _session_for_write() as session:
            if not values.get('uuid'):
                values['uuid'] = uuidutils.generate_uuid()

            network = models.Network()
            network.update(values)
            try:
                session.add(network)
                session.flush()
            except db_exc.DBDuplicateEntry as e:
                # The constraint spans two columns and its index is named
                # uniq_network0neutron_net_id_host, which oslo.db splits on
                # '0' into the single pseudo-column 'neutron_net_id_host'.
                # An equality test never matches it, so a duplicate on the
                # real constraint was reported as a uuid collision and the
                # caller's recovery path -- which only runs for
                # neutron_net_id -- was skipped.
                if any('neutron_net_id' in c for c in e.columns):
                    raise exception.NetworkAlreadyExists(
                        field='neutron_net_id', value=values['neutron_net_id'])
                else:
                    raise exception.NetworkAlreadyExists(
                        field='UUID', value=values['uuid'])
            return network

    @oslo_db_api.retry_on_deadlock
    def update_network(self, context, network_uuid, values):
        # NOTE(dtantsur): this can lead to very strange errors
        if 'uuid' in values:
            msg = _("Cannot overwrite UUID for an existing docker network.")
            raise exception.InvalidParameterValue(err=msg)
        return self._do_update_network(network_uuid, values)

    @oslo_db_api.retry_on_deadlock
    def _do_update_network(self, network_uuid, values):
        with _session_for_write() as session:
            query = session.query(models.Network)
            query = add_identity_filter(query, network_uuid)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.NetworkNotFound(network=network_uuid)

            ref.update(values)
        return ref

    def get_network_by_uuid(self, context, network_uuid):
        with _session_for_read() as session:
            query = session.query(models.Network)
            query = self._add_project_filters(context, query)
            query = query.filter_by(uuid=network_uuid)
            try:
                return query.one()
            except NoResultFound:
                raise exception.NetworkNotFound(network=network_uuid)

    @oslo_db_api.retry_on_deadlock
    def destroy_network(self, context, network_uuid):
        with _session_for_write() as session:
            query = session.query(models.Network)
            query = add_identity_filter(query, network_uuid)
            count = query.delete()
            if count != 1:
                raise exception.NetworkNotFound(network=network_uuid)

    def list_exec_instances(self, context, filters=None, limit=None,
                            marker=None, sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.ExecInstance)
            query = self._add_exec_instances_filters(query, filters)
            return _paginate_query(models.ExecInstance, limit, marker,
                                   sort_key, sort_dir, query)

    def _add_exec_instances_filters(self, query, filters):
        filter_names = ['container_id', 'exec_id', 'token']
        return self._add_filters(query, models.ExecInstance, filters=filters,
                                 filter_names=filter_names)

    @oslo_db_api.retry_on_deadlock
    def create_exec_instance(self, context, values):
        with _session_for_write() as session:
            exec_inst = models.ExecInstance()
            exec_inst.update(values)
            try:
                session.add(exec_inst)
                session.flush()
            except db_exc.DBDuplicateEntry:
                raise exception.ExecInstanceAlreadyExists(
                    exec_id=values['exec_id'])
            return exec_inst

    _CONSOLE_TOKEN_FIELDS = {'attach': 'websocket_token',
                             'logs': 'logs_token'}

    # How often a row's tokens are read and written again when somebody
    # else changed them in between. Each loss is to a writer that got
    # through, so it ends; the bound is for a row that is never still.
    _CONSOLE_TOKEN_TRIES = 20

    def _change_console_tokens(self, container_uuid, field, change):
        """Write `change(tokens)` over the tokens the row holds, whole.

        The column holds every token of one kind, a space between them,
        and two requests change it at once: one adds its token while
        another's is being used. Written only if the row still holds
        what was read, and read again if it does not, so that neither
        is lost to the other. `change` returns the new list, or None to
        leave the row alone; what it was given is returned, or None if
        the row was left alone.
        """
        column = getattr(models.Container, field)
        for _attempt in range(self._CONSOLE_TOKEN_TRIES):
            with _session_for_write() as session:
                row = session.query(column).filter(
                    models.Container.uuid == container_uuid).first()
                if row is None:
                    raise exception.ContainerNotFound(
                        container=container_uuid)
                was = row[0]
                tokens = (was or '').split()
                now = change(list(tokens))
                if now is None:
                    return None
                query = session.query(models.Container).filter(
                    models.Container.uuid == container_uuid)
                query = (query.filter(column.is_(None)) if was is None
                         else query.filter(column == was))
                if query.update({field: ' '.join(now) or None},
                                synchronize_session=False) == 1:
                    return tokens
        raise exception.Conflict(
            'The session tokens of container %s kept changing; try again.'
            % container_uuid)

    @oslo_db_api.retry_on_deadlock
    def hold_console_token(self, context, container_uuid, kind, token):
        field = self._CONSOLE_TOKEN_FIELDS[kind]
        self._change_console_tokens(
            container_uuid, field,
            lambda tokens: (tokens + [token])[-consts.CONSOLE_TOKENS_HELD:])

    @oslo_db_api.retry_on_deadlock
    def consume_console_token(self, context, container_uuid, kind, token,
                              exec_id=None):
        if not token:
            return False
        if kind != 'exec':
            field = self._CONSOLE_TOKEN_FIELDS[kind]
            try:
                return self._change_console_tokens(
                    container_uuid, field,
                    lambda tokens: ([held for held in tokens
                                     if held != token]
                                    if token in tokens else None)
                ) is not None
            except exception.ContainerNotFound:
                return False
        with _session_for_write() as session:
            container_id = session.query(models.Container.id).filter_by(
                uuid=container_uuid).scalar()
            query = session.query(models.ExecInstance).filter_by(
                container_id=container_id, exec_id=exec_id, token=token)
            return query.update({'token': None},
                                synchronize_session=False) == 1

    def count_usage(self, context, container_type, project_id, flag):
        with _session_for_read() as session:
            if flag == 'containers':
                project_query = self._taking_from_quota(session.query(
                    func.count(models.Container.id)), project_id)
            elif flag in ['disk', 'cpu', 'memory']:
                project_query = self._taking_from_quota(session.query(
                    func.sum(getattr(models.Container, flag))), project_id)

            return project_query.first()

    def _add_registries_filters(self, query, filters):
        filter_names = ['name', 'domain', 'username', 'project_id', 'user_id']
        return self._add_filters(query, models.Registry, filters=filters,
                                 filter_names=filter_names)

    def list_registries(self, context, filters=None, limit=None,
                        marker=None, sort_key=None, sort_dir=None):
        with _session_for_read() as session:
            query = session.query(models.Registry)
            query = self._add_project_filters(context, query)
            query = self._add_registries_filters(query, filters)
            result = _paginate_query(models.Registry, limit, marker,
                                     sort_key, sort_dir, query)

        for row in result:
            row['password'] = crypt.decrypt(row['password'])
        return result

    @oslo_db_api.retry_on_deadlock
    def create_registry(self, context, values):
        with _session_for_write() as session:
            # ensure defaults are present for new registries
            if not values.get('uuid'):
                values['uuid'] = uuidutils.generate_uuid()

            original_password = values.get('password')
            if original_password:
                values['password'] = crypt.encrypt(values.get('password'))

            registry = models.Registry()
            registry.update(values)
            try:
                session.add(registry)
                session.flush()
            except db_exc.DBDuplicateEntry:
                raise exception.RegistryAlreadyExists(
                    field='UUID', value=values['uuid'])

        if original_password:
            # the password is encrypted but we want to return the original
            # password
            registry['password'] = original_password

        return registry

    @oslo_db_api.retry_on_deadlock
    def update_registry(self, context, registry_uuid, values):
        # NOTE(dtantsur): this can lead to very strange errors
        if 'uuid' in values:
            msg = _("Cannot overwrite UUID for an existing registry.")
            raise exception.InvalidParameterValue(err=msg)

        original_password = values.get('password')
        if original_password:
            values['password'] = crypt.encrypt(values.get('password'))

        updated = self._do_update_registry(registry_uuid, values)

        if original_password:
            # the password is encrypted but we want to return the original
            # password
            updated['password'] = original_password

        return updated

    @oslo_db_api.retry_on_deadlock
    def _do_update_registry(self, registry_uuid, values):
        with _session_for_write() as session:
            query = session.query(models.Registry)
            query = add_identity_filter(query, registry_uuid)
            try:
                ref = query.with_for_update().one()
            except NoResultFound:
                raise exception.RegistryNotFound(registry=registry_uuid)

            ref.update(values)
        return ref

    def get_registry_by_id(self, context, registry_id):
        with _session_for_read() as session:
            query = session.query(models.Registry)
            query = self._add_project_filters(context, query)
            query = query.filter_by(id=registry_id)
            try:
                result = query.one()
            except NoResultFound:
                raise exception.RegistryNotFound(registry=registry_id)

        result['password'] = crypt.decrypt(result['password'])
        return result

    def get_registry_by_uuid(self, context, registry_uuid):
        with _session_for_read() as session:
            query = session.query(models.Registry)
            query = self._add_project_filters(context, query)
            query = query.filter_by(uuid=registry_uuid)
            try:
                result = query.one()
            except NoResultFound:
                raise exception.RegistryNotFound(registry=registry_uuid)

        result['password'] = crypt.decrypt(result['password'])
        return result

    def get_registry_by_name(self, context, registry_name):
        with _session_for_read() as session:
            query = session.query(models.Registry)
            query = self._add_project_filters(context, query)
            query = query.filter_by(name=registry_name)
            try:
                result = query.one()
            except NoResultFound:
                raise exception.RegistryNotFound(registry=registry_name)
            except MultipleResultsFound:
                raise exception.Conflict('Multiple registries exist with same '
                                         'name. Please use the registry uuid '
                                         'instead.')

        result['password'] = crypt.decrypt(result['password'])
        return result

    @oslo_db_api.retry_on_deadlock
    def destroy_registry(self, context, registry_uuid):
        with _session_for_write() as session:
            query = session.query(models.Registry)
            query = add_identity_filter(query, registry_uuid)
            try:
                count = query.delete()
                if count != 1:
                    raise exception.RegistryNotFound(registry=registry_uuid)
            except db_exc.DBReferenceError:
                raise exception.Conflict('Failed to delete registry '
                                         '%(registry)s since it is in use.',
                                         registry=registry_uuid)

    @staticmethod
    def _image_digest_query(session, project_id, architecture, image):
        return session.query(models.ImageDigest).filter_by(
            project_id=project_id, architecture=architecture,
            image_key=hashlib.sha256(image.encode()).hexdigest())

    def get_image_digest(self, context, project_id, architecture, image):
        with _session_for_read() as session:
            row = self._image_digest_query(
                session, project_id, architecture, image).first()
            if row is None:
                return None, None
            return row.digest, row.updated_at or row.created_at

    @oslo_db_api.retry_on_deadlock
    def set_image_digest(self, context, project_id, architecture, image,
                         digest):
        values = (project_id, architecture, image, digest)
        if not self._update_image_digest(*values):
            try:
                self._add_image_digest(*values)
            except db_exc.DBDuplicateEntry:
                # Another node pulled it for the first time just now.
                self._update_image_digest(*values)

    @oslo_db_api.retry_on_deadlock
    def _update_image_digest(self, project_id, architecture, image, digest):
        with _session_for_write() as session:
            row = self._image_digest_query(
                session, project_id, architecture, image).first()
            if row:
                # Said, for it to be written when the digest is the same too.
                row.update({'digest': digest,
                            'updated_at': timeutils.utcnow()})
            return row is not None

    @oslo_db_api.retry_on_deadlock
    def _add_image_digest(self, project_id, architecture, image, digest):
        with _session_for_write() as session:
            session.add(models.ImageDigest(
                project_id=project_id, architecture=architecture,
                image_key=hashlib.sha256(image.encode()).hexdigest(),
                image=image, digest=digest))
