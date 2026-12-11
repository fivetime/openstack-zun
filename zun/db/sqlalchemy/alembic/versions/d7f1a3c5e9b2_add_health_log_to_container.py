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

"""add health_log and failing_streak to container

Revision ID: d7f1a3c5e9b2
Revises: c4d8e2f6a1b3
Create Date: 2026-12-11 06:20:00.000000

"""

from alembic import op
import sqlalchemy as sa

revision = 'd7f1a3c5e9b2'
down_revision = 'c4d8e2f6a1b3'
branch_labels = None
depends_on = None


def upgrade():
    # The healthcheck's verdict was kept and what it rested on was not:
    # an unhealthy container could not be asked what its check printed.
    # Both nullable: null is a container with no healthcheck, or one not
    # looked at since this was added.
    op.add_column('container',
                  sa.Column('health_log', sa.Text(), nullable=True))
    op.add_column('container',
                  sa.Column('failing_streak', sa.Integer(), nullable=True))
