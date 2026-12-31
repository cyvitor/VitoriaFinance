"""Metas financeiras SMART criadas pelo app e pelo chat."""
from alembic import op
import sqlalchemy as sa

revision = "0030_smart_goals"
down_revision = "0029_mobile_api_sessions"
branch_labels = None
depends_on = None


def _tables():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _indexes(table: str):
    return {item["name"] for item in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    if "financial_goals" not in _tables():
        op.create_table(
            "financial_goals",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
            sa.Column("person_id", sa.Integer(), sa.ForeignKey("people.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("goal_type", sa.String(20), nullable=False),
            sa.Column("title", sa.String(180), nullable=False),
            sa.Column("sentence", sa.Text(), nullable=False),
            sa.Column("target_amount", sa.Numeric(14, 2), nullable=True),
            sa.Column("saved_amount", sa.Numeric(14, 2), nullable=False, server_default="0"),
            sa.Column("weekly_amount", sa.Numeric(14, 2), nullable=True),
            sa.Column("days_per_week", sa.Integer(), nullable=True),
            sa.Column("hour_label", sa.String(8), nullable=True),
            sa.Column("start_date", sa.Date(), nullable=False),
            sa.Column("end_date", sa.Date(), nullable=False),
            sa.Column("weeks", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="active"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
    existing = _indexes("financial_goals")
    for column in ("workspace_id", "person_id", "user_id", "status"):
        name = f"ix_financial_goals_{column}"
        if name not in existing:
            op.create_index(name, "financial_goals", [column])


def downgrade() -> None:
    if "financial_goals" not in _tables():
        return
    existing = _indexes("financial_goals")
    for column in ("status", "user_id", "person_id", "workspace_id"):
        name = f"ix_financial_goals_{column}"
        if name in existing:
            op.drop_index(name, table_name="financial_goals")
    op.drop_table("financial_goals")
