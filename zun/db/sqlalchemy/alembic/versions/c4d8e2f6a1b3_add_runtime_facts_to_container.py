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


"""add restart_count, oom_killed, finished_at and sequence to container

Revision ID: c4d8e2f6a1b3
Revises: a7c3e9d2b4f1
Create Date: 2026-12-11

"""

from alembic import op
import sqlalchemy as sa

revision = 'c4d8e2f6a1b3'
down_revision = 'a7c3e9d2b4f1'
branch_labels = None
depends_on = None


def upgrade():
    # What a runtime does to a container by itself -- restarts it under
    # its policy, ends it for want of memory -- was read by nothing: the
    # count stayed with the runtime, and the moment a process ended was
    # reported as the moment somebody looked. All nullable: null is "not
    # known", which for a container made before this is the truth.
    op.add_column('container',
                  sa.Column('restart_count', sa.Integer(), nullable=True))
    op.add_column('container',
                  sa.Column('oom_killed', sa.Boolean(), nullable=True))
    op.add_column('container',
                  sa.Column('finished_at', sa.DateTime(), nullable=True))
    # Orders the notifications of one container: they are sent without a
    # key and arrive through several partitions.
    op.add_column('container',
                  sa.Column('sequence', sa.Integer(), nullable=True))
