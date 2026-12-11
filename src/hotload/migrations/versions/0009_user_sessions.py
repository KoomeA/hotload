"""Signed-in devices: user_sessions.

Revision ID: 0009
"""

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade() -> None:
    if "user_sessions" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "user_sessions",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("user_id", sa.String(32), nullable=False, index=True),
        sa.Column("label", sa.String(80), nullable=False, server_default=""),
        sa.Column("network", sa.String(48), nullable=False, server_default=""),
        sa.Column("created", sa.Float, nullable=False),
        sa.Column("last_seen", sa.Float, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("user_sessions")
