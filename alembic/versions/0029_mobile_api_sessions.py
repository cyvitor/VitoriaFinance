"""Sessões bearer persistentes do app mobile."""
from alembic import op
import sqlalchemy as sa

revision = "0029_mobile_api_sessions"
down_revision = "0028_expense_category_choice"
branch_labels = None
depends_on = None


def _tables():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _indexes(table: str):
    return {item["name"] for item in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    if "mobile_api_sessions" not in _tables():
        op.create_table(
            "mobile_api_sessions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("token_hash", sa.String(length=64), nullable=False),
            sa.Column("device_name", sa.String(length=120), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
    existing = _indexes("mobile_api_sessions")
    if "ix_mobile_api_sessions_user_id" not in existing:
        op.create_index("ix_mobile_api_sessions_user_id", "mobile_api_sessions", ["user_id"])
    if "ix_mobile_api_sessions_token_hash" not in existing:
        op.create_index("ix_mobile_api_sessions_token_hash", "mobile_api_sessions", ["token_hash"], unique=True)
    if "ix_mobile_api_sessions_expires_at" not in existing:
        op.create_index("ix_mobile_api_sessions_expires_at", "mobile_api_sessions", ["expires_at"])


def downgrade() -> None:
    if "mobile_api_sessions" not in _tables():
        return
    existing = _indexes("mobile_api_sessions")
    for name in ("ix_mobile_api_sessions_expires_at", "ix_mobile_api_sessions_token_hash",
                 "ix_mobile_api_sessions_user_id"):
        if name in existing:
            op.drop_index(name, table_name="mobile_api_sessions")
    op.drop_table("mobile_api_sessions")
