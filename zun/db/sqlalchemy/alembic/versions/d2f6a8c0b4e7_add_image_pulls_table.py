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

"""add image_pulls table

Revision ID: d2f6a8c0b4e7
Revises: c8d1e4f7a2b5
Create Date: 2026-12-17 07:00:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'd2f6a8c0b4e7'
down_revision = 'c8d1e4f7a2b5'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.create_table(
        'image_pulls',
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('project_id', sa.String(255), nullable=False),
        sa.Column('host', sa.String(255), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
        mysql_engine='InnoDB',
    )
    op.create_index('ix_image_pulls_project_id', 'image_pulls',
                    ['project_id'])


def downgrade():
    op.drop_table('image_pulls')
