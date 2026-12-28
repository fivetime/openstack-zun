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

"""add fenced to zun_service

Revision ID: d2f6a9c4e8b1
Revises: c8d1e4f7a2b5
Create Date: 2026-12-28 22:00:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'd2f6a9c4e8b1'
down_revision = 'c8d1e4f7a2b5'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    # False for a host that is forced down now: nobody knows whether it
    # has been heard from since.
    op.add_column('zun_service',
                  sa.Column('fenced', sa.Boolean(), nullable=False,
                            server_default=sa.sql.false()))


def downgrade():
    op.drop_column('zun_service', 'fenced')
