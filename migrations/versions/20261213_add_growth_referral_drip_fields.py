"""Add referral, onboarding drip, and exam checklist fields to users.

Revision ID: 20261213_growth_fields
Revises: 20261206_user_events
Create Date: 2026-12-13 17:30:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "20261213_growth_fields"
down_revision: Union[str, None] = "20261206_user_events"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("referred_by", sa.BigInteger(), nullable=True))
    op.add_column("users", sa.Column("unlocked_all_themes", sa.Boolean(), server_default="f", nullable=False))
    op.add_column("users", sa.Column("drip_stage", sa.Integer(), server_default="0", nullable=False))
    op.add_column("users", sa.Column("passed_exams_json", sa.Text(), nullable=True))
    op.create_index("idx_user_referred_by", "users", ["referred_by"], unique=False)


def downgrade() -> None:
    op.drop_index("idx_user_referred_by", table_name="users")
    op.drop_column("users", "passed_exams_json")
    op.drop_column("users", "drip_stage")
    op.drop_column("users", "unlocked_all_themes")
    op.drop_column("users", "referred_by")
