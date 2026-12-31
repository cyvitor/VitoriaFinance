"""Guarda a escolha do usuário de manter a meta acima da sobra recente."""
from alembic import op
import sqlalchemy as sa

revision = "0031_smart_goal_feasibility"
down_revision = "0030_smart_goals"
branch_labels = None
depends_on = None


def _tables():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns():
    if "financial_goals" not in _tables():
        return set()
    return {item["name"] for item in sa.inspect(op.get_bind()).get_columns("financial_goals")}


def upgrade() -> None:
    if "is_tight" not in _columns():
        op.add_column("financial_goals", sa.Column(
            "is_tight", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    if "is_tight" in _columns():
        op.drop_column("financial_goals", "is_tight")
