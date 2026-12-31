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

"""add grace_period to container

The seconds the containers of a capsule are given to stop by themselves
when it is deleted. Null for one that asked for none, which is stopped
with no time at all, as every capsule was.

Revision ID: e7f1b5d9c3a4
Revises: d5e9a3c7b1f2
Create Date: 2026-12-31 05:30:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'e7f1b5d9c3a4'
down_revision = 'd5e9a3c7b1f2'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column('container',
                  sa.Column('grace_period', sa.Integer(), nullable=True))


def downgrade():
    op.drop_column('container', 'grace_period')
