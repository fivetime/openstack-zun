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

"""add sub_path to volume_mapping

What of a volume is mounted, relative to its root: a directory or a file
in it rather than all of it.

Revision ID: b5c7d9e1f3a6
Revises: e3b8d5a2c7f4
Create Date: 2026-12-13 03:00:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'b5c7d9e1f3a6'
down_revision = 'e3b8d5a2c7f4'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column('volume_mapping',
                  sa.Column('sub_path', sa.String(1024), nullable=True))


def downgrade():
    op.drop_column('volume_mapping', 'sub_path')
