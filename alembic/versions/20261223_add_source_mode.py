"""Add mode column to sources table (enabled, monitor_only, disabled)

Revision ID: 20261223_add_source_mode
Revises: 6431e9c20a05
Create Date: 2026-12-23 17:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '20261223_add_source_mode'
down_revision: Union[str, Sequence[str], None] = '6431e9c20a05'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    columns = [c['name'] for c in inspector.get_columns('sources')]
    if 'mode' not in columns:
        op.add_column(
            'sources',
            sa.Column('mode', sa.String(), nullable=False, server_default='enabled'),
        )
        op.execute("UPDATE sources SET mode = 'disabled' WHERE is_enabled = 0")


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    columns = [c['name'] for c in inspector.get_columns('sources')]
    if 'mode' in columns:
        with op.batch_alter_table('sources') as batch_op:
            batch_op.drop_column('mode')
