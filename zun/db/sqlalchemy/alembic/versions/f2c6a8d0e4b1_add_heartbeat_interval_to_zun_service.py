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

"""add heartbeat_interval to zun_service

The seconds between two heartbeats of the service, as the service itself
runs: what one who waits for a silent host has to wait at least. Null for
a service that has not said, one started before this.

Revision ID: f2c6a8d0e4b1
Revises: e7f1b5d9c3a4
Create Date: 2026-12-31 09:30:00.000000

"""

# revision identifiers, used by Alembic.
revision = 'f2c6a8d0e4b1'
down_revision = 'e7f1b5d9c3a4'
branch_labels = None
depends_on = None

from alembic import op
import sqlalchemy as sa


def upgrade():
    op.add_column('zun_service',
                  sa.Column('heartbeat_interval', sa.Integer(),
                            nullable=True))
