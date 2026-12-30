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

"""add address_placeholders to container

The marks a capsule left where its own addresses go, and what each stands
for. Kept with the capsule because its members are made again from the
record, and filled again each time.

Revision ID: b2d6f8a0c4e5
Revises: a1c5e7d9f3b4
Create Date: 2026-12-30 19:00:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'b2d6f8a0c4e5'
down_revision = 'a1c5e7d9f3b4'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column('container',
                  sa.Column('address_placeholders', sa.Text(),
                            nullable=True))


def downgrade():
    op.drop_column('container', 'address_placeholders')
