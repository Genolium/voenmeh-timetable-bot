"""Add user_events table and users.acq_source column.

Revision ID: 20261206_user_events
Revises: 20261124_rules_groups
Create Date: 2026-12-06 13:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261206_user_events"
down_revision: Union[str, None] = "20261124_rules_groups"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("acq_source", sa.String(length=128), nullable=True))
    op.create_index("idx_user_acq_source", "users", ["acq_source"], unique=False)

    op.create_table(
        "user_events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("feature", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("meta_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.TIMESTAMP(), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_user_events_created_at", "user_events", ["created_at"], unique=False)
    op.create_index("idx_user_events_user_created", "user_events", ["user_id", "created_at"], unique=False)
    op.create_index("idx_user_events_feature_created", "user_events", ["feature", "created_at"], unique=False)
    op.create_index(
        "idx_user_events_type_action_created",
        "user_events",
        ["event_type", "action", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_user_events_type_action_created", table_name="user_events")
    op.drop_index("idx_user_events_feature_created", table_name="user_events")
    op.drop_index("idx_user_events_user_created", table_name="user_events")
    op.drop_index("idx_user_events_created_at", table_name="user_events")
    op.drop_table("user_events")

    op.drop_index("idx_user_acq_source", table_name="users")
    op.drop_column("users", "acq_source")
