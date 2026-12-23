"""Add priority check flag and 24h cooldown to friends

Revision ID: f1a2b3c4d5e6
Revises: e7c9a1b2d3f4
Create Date: 2026-12-23 00:00:00.000000

"""
import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'f1a2b3c4d5e6'
down_revision = 'e7c9a1b2d3f4'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('friends', schema=None) as batch_op:
        batch_op.add_column(sa.Column('priority_check_requested', sa.Boolean(), nullable=False, server_default=sa.false()))
        batch_op.add_column(sa.Column('last_priority_check', sa.BigInteger(), nullable=False, server_default='0'))


def downgrade():
    with op.batch_alter_table('friends', schema=None) as batch_op:
        batch_op.drop_column('last_priority_check')
        batch_op.drop_column('priority_check_requested')
