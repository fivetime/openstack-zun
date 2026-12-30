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

"""add cleaned to zun_service, and the table of moves

Revision ID: e3a7b5c9d1f2
Revises: d2f6a9c4e8b1
Create Date: 2026-12-30 10:30:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'e3a7b5c9d1f2'
down_revision = 'd2f6a9c4e8b1'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    # False for every host there is: none has said yet that it holds
    # nothing but what the records put on it.
    op.add_column('zun_service',
                  sa.Column('cleaned', sa.Boolean(), nullable=False,
                            server_default=sa.false()))
    op.create_table(
        'container_move',
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('uuid', sa.String(36), nullable=False),
        sa.Column('resource_uuid', sa.String(36), nullable=False),
        sa.Column('resource_type', sa.String(16), nullable=False),
        sa.Column('project_id', sa.String(255), nullable=True),
        sa.Column('source_host', sa.String(255), nullable=False),
        sa.Column('source_container_id', sa.String(255), nullable=True),
        sa.Column('dest_host', sa.String(255), nullable=True),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('reason', sa.String(64), nullable=True),
        sa.Column('detail', sa.String(255), nullable=True),
        sa.Column('finished_at', sa.DateTime(), nullable=True),
        sa.Column('source_cleaned', sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        # The object's uuid while the move is under way and empty once it
        # has ended: unique, so an object has one move under way at most.
        sa.Column('under_way', sa.String(36), nullable=True),
        sa.UniqueConstraint('uuid', name='uniq_container_move0uuid'),
        sa.UniqueConstraint('under_way',
                            name='uniq_container_move0under_way'),
        sa.Index('container_move_source_host_idx', 'source_host',
                 'source_cleaned'),
        sa.Index('container_move_resource_uuid_idx', 'resource_uuid'),
        mysql_engine='InnoDB',
    )


def downgrade():
    op.drop_table('container_move')
    op.drop_column('zun_service', 'cleaned')
