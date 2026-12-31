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

"""add failed_container and given_name to container

The container a capsule failed on, by the name its template gave. Zun
names the members of a capsule itself and dropped what the template
called them, so that is kept with each member as well.

Revision ID: d5e9a3c7b1f2
Revises: c3d7f9a1b5e6
Create Date: 2026-12-31 05:00:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'd5e9a3c7b1f2'
down_revision = 'c3d7f9a1b5e6'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column('container',
                  sa.Column('given_name', sa.String(length=255),
                            nullable=True))
    op.add_column('container',
                  sa.Column('failed_container', sa.String(length=255),
                            nullable=True))


def downgrade():
    op.drop_column('container', 'failed_container')
    op.drop_column('container', 'given_name')
