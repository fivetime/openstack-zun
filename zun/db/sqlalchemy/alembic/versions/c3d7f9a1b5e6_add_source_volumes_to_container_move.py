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

"""add source_volumes to container_move

The volumes the host a move was from had connected: let go in Cinder by
the move, and on the host itself only when it is back.

Revision ID: c3d7f9a1b5e6
Revises: b2d6f8a0c4e5
Create Date: 2026-12-30 23:00:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'c3d7f9a1b5e6'
down_revision = 'b2d6f8a0c4e5'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column('container_move',
                  sa.Column('source_volumes', sa.Text(), nullable=True))


def downgrade():
    op.drop_column('container_move', 'source_volumes')
