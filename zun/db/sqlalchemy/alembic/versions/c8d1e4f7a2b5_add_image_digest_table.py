# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""add image_digest table

Revision ID: c8d1e4f7a2b5
Revises: b5c7d9e1f3a6
Create Date: 2026-12-16 18:00:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'c8d1e4f7a2b5'
down_revision = 'b5c7d9e1f3a6'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.create_table(
        'image_digest',
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.Column('id', sa.Integer(), primary_key=True, nullable=False),
        sa.Column('project_id', sa.String(255), nullable=False),
        sa.Column('architecture', sa.String(32), nullable=False),
        sa.Column('image_key', sa.String(64), nullable=False),
        sa.Column('image', sa.String(512), nullable=False),
        sa.Column('digest', sa.String(255), nullable=False),
        sa.UniqueConstraint(
            'project_id', 'architecture', 'image_key',
            name='uniq_image_digest0project_id0architecture0image_key'),
        mysql_engine='InnoDB',
    )


def downgrade():
    op.drop_table('image_digest')
