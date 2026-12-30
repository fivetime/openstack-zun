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

"""add client_token to container

What the caller that made a capsule calls it, unique in its project: a
caller that asks again after losing the answer is told of the one it has,
and two requests at one moment cannot both be let through, which looking
for the name first and inserting after does not give.

Revision ID: a1c5e7d9f3b4
Revises: f4b8c6d0e2a3
Create Date: 2026-12-30 18:00:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'a1c5e7d9f3b4'
down_revision = 'f4b8c6d0e2a3'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column('container',
                  sa.Column('client_token', sa.String(length=255),
                            nullable=True))
    # Rows without one are not held apart: a unique key takes any number
    # of nulls.
    op.create_unique_constraint(
        'uniq_container0project_id0client_token', 'container',
        ['project_id', 'client_token'])


def downgrade():
    op.drop_constraint('uniq_container0project_id0client_token',
                       'container', type_='unique')
    op.drop_column('container', 'client_token')
