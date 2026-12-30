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

"""The moves of containers and capsules off hosts that lost power.

Read here and not off the containers: a moved one names its new host, and
one deleted since is not listed at all, so "what became of everything
that was on that host" has no other answer.
"""

from urllib import parse

import pecan

from zun.api.controllers import base
from zun.api.controllers import versions
from zun.api import utils as api_utils
from zun.common import exception
from zun.common.i18n import _
from zun.common import policy
from zun.db import api as dbapi

SINCE = '1.85'

#: What a move says of itself, and nothing of the runtime it was taken from.
FIELDS = ('uuid', 'resource_uuid', 'resource_type', 'source_host',
          'dest_host', 'status', 'reason', 'detail', 'created_at',
          'updated_at', 'finished_at', 'source_cleaned')

UNDER_WAY = ('claimed', 'releasing', 'scheduling', 'rebuilding',
             'abandoning')
OVER = ('done', 'error', 'abandoned')

_FILTERS = ('source_host', 'dest_host', 'resource_type', 'resource_uuid')
_SORT_KEYS = ('created_at', 'updated_at', 'finished_at', 'status')


def format_move(move):
    said = {}
    for name in FIELDS:
        value = move.get(name)
        if hasattr(value, 'isoformat'):
            value = value.isoformat()
        said[name] = value
    return said


def refuse_before(version=SINCE):
    if pecan.request.version < versions.Version('', '', '', version):
        raise exception.NotFound(_(
            'Moves are asked for with version %s or later') % version)


class MovesController(base.Controller):
    """GET /v1/moves"""

    @pecan.expose('json')
    @exception.wrap_pecan_controller_exception
    def get_all(self, **kwargs):
        refuse_before()
        context = pecan.request.context
        policy.enforce(context, 'move:get_all', action='move:get_all')

        known = set(_FILTERS) | {'status', 'limit', 'marker', 'sort_key',
                                 'sort_dir'}
        unknown = sorted(set(kwargs) - known)
        if unknown:
            raise exception.InvalidValue(_(
                'Moves are not asked for by %s') % ', '.join(unknown))
        filters = {name: kwargs[name] for name in _FILTERS if name in kwargs}
        if filters.get('resource_type') not in (None, 'container',
                                                'capsule'):
            raise exception.InvalidValue(_(
                'resource_type is container or capsule'))
        if kwargs.get('status'):
            wanted = [s for s in kwargs['status'].split(',') if s]
            unknown = sorted(set(wanted) - set(UNDER_WAY + OVER))
            if unknown:
                raise exception.InvalidValue(_(
                    'No move is ever %s') % ', '.join(unknown))
            filters['status'] = wanted
        limit = api_utils.validate_limit(kwargs.get('limit'))
        sort_dir = api_utils.validate_sort_dir(kwargs.get('sort_dir', 'asc'))
        sort_key = kwargs.get('sort_key', 'created_at')
        if sort_key not in _SORT_KEYS:
            raise exception.InvalidValue(_(
                'Moves are sorted by one of %s') % ', '.join(_SORT_KEYS))

        moves = dbapi.list_moves(context, filters, limit=limit,
                                 marker=kwargs.get('marker'),
                                 sort_key=sort_key, sort_dir=sort_dir)
        answer = {'moves': [format_move(move) for move in moves],
                  'next': None}
        if limit and len(moves) == limit:
            # Everything that was asked for, and where this page ended.
            asked = {k: v for k, v in kwargs.items() if k != 'marker'}
            asked.update(limit=limit, marker=moves[-1]['uuid'])
            answer['next'] = '%s/v1/moves?%s' % (
                pecan.request.host_url, parse.urlencode(sorted(asked.items())))
        return answer
