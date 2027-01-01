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

"""a volume mapping may outlive its container

A forced delete goes on past a disconnect that failed, and the mapping
is what knows the volume is still connected on the host and in use in
Cinder: it has to stay until the volume is let go. The foreign key to
the container made that impossible -- the container's record could not
be deleted while a mapping named it -- so the mapping was deleted first
and the volume left with nothing that knew of it.

Revision ID: a3d7c9e1f5b2
Revises: f2c6a8d0e4b1
Create Date: 2027-01-01 10:20:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'a3d7c9e1f5b2'
down_revision = 'f2c6a8d0e4b1'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa

VOLUME_MAPPING = 'volume_mapping'
CONTAINER = 'container'


#: How long the drop waits for the table, in seconds. It needs the table
#: to itself for an instant, and waiting for that behind a transaction
#: that stays open keeps everybody who comes after waiting as well:
#: given up instead, and the migration run again.
LOCK_WAIT = 30


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == 'mysql':
        op.execute('SET SESSION lock_wait_timeout = %d' % LOCK_WAIT)
    inspector = sa.inspect(bind)
    for foreign_key in inspector.get_foreign_keys(VOLUME_MAPPING):
        if foreign_key.get('referred_table') == CONTAINER:
            op.drop_constraint(foreign_key.get('name'), VOLUME_MAPPING,
                               type_='foreignkey')
