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

"""add container_driver to compute_node

Which program makes containers on a host: docker or cri. A container
moved off a host that lost power is made again by the same kind, since
what the two take and how what they make behaves is not the same, and
nothing else on record says which a host has.

Revision ID: f4b8c6d0e2a3
Revises: e3a7b5c9d1f2
Create Date: 2026-12-30 16:00:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'f4b8c6d0e2a3'
down_revision = 'e3a7b5c9d1f2'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column('compute_node',
                  sa.Column('container_driver', sa.String(length=64),
                            nullable=True))


def downgrade():
    op.drop_column('compute_node', 'container_driver')
