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

"""one row for each quota, a key for quota_usages, and quota locks

Revision ID: e3b8d5a2c7f4
Revises: d7f1a3c5e9b2
Create Date: 2026-12-12 07:40:00.000000

"""

from alembic import op
import sqlalchemy as sa

revision = 'e3b8d5a2c7f4'
down_revision = 'd7f1a3c5e9b2'
branch_labels = None
depends_on = None


def upgrade():
    # A quota was set by inserting it and, told it exists, updating it.
    # Nothing in the table said it exists, so each change added a row. The
    # last one set is the one meant.
    quotas = sa.table('quotas', sa.column('id', sa.Integer),
                      sa.column('project_id', sa.String),
                      sa.column('resource', sa.String))
    bind = op.get_bind()
    newest = {}
    stale = []
    for row in bind.execute(sa.select(
            quotas.c.id, quotas.c.project_id,
            quotas.c.resource).order_by(quotas.c.id)).fetchall():
        # As the index compares them: without regard to case.
        key = ((row.project_id or '').lower(), row.resource.lower())
        if row.project_id is not None and key in newest:
            stale.append(newest[key])
        newest[key] = row.id
    for quota_id in stale:
        bind.execute(quotas.delete().where(quotas.c.id == quota_id))
    with op.batch_alter_table('quotas') as batch_op:
        batch_op.create_unique_constraint(
            'uniq_quotas0project_id0resource', ['project_id', 'resource'])

    # Made without a key until now, and a Galera cluster in strict mode
    # refuses to delete from such a table: no project's quotas could be
    # deleted. A database made since has the key from 012a730926e8.
    keyed = sa.inspect(bind).get_pk_constraint(
        'quota_usages')['constrained_columns']
    if bind.dialect.name == 'mysql' and not keyed:
        op.execute('ALTER TABLE quota_usages '
                   'MODIFY id INTEGER NOT NULL AUTO_INCREMENT, '
                   'ADD PRIMARY KEY (id)')

    op.create_table(
        'quota_locks',
        sa.Column('created_at', sa.DateTime()),
        sa.Column('updated_at', sa.DateTime()),
        sa.Column('project_id', sa.String(length=255), nullable=False),
        sa.Column('serial', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('project_id'),
        mysql_engine='InnoDB'
    )
    op.create_table(
        'quota_reservations',
        sa.Column('created_at', sa.DateTime()),
        sa.Column('updated_at', sa.DateTime()),
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('project_id', sa.String(length=255), nullable=False),
        sa.Column('container_uuid', sa.String(length=36), nullable=False),
        sa.Column('cpu', sa.Float(), nullable=True),
        sa.Column('memory', sa.Integer(), nullable=True),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        mysql_engine='InnoDB'
    )
    op.create_index('ix_quota_reservations_project_id',
                    'quota_reservations', ['project_id'])
