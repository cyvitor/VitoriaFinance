"""Categoria no gasto rapido: excecao pontual e opcoes pendentes."""
from alembic import op
import sqlalchemy as sa

revision = "0028_expense_category_choice"
down_revision = "0027_ai_pending_media"
branch_labels = None
depends_on = None

DRAFT_COLUMNS = (
    ("one_time_category", lambda: sa.Column("one_time_category", sa.Boolean(), nullable=False,
                                            server_default=sa.false())),
    ("category_source", lambda: sa.Column("category_source", sa.String(20), nullable=True)),
    ("category_request", lambda: sa.Column("category_request", sa.String(120), nullable=True)),
    ("category_options", lambda: sa.Column("category_options", sa.Text(), nullable=True)),
    ("category_attempts", lambda: sa.Column("category_attempts", sa.Integer(), nullable=False,
                                            server_default="0")),
)
TRANSACTION_COLUMNS = (
    ("category_exception", lambda: sa.Column("category_exception", sa.Boolean(), nullable=False,
                                             server_default=sa.false())),
)


def _columns(table: str) -> set[str]:
    return {item["name"] for item in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    existing = _columns("telegram_expense_drafts")
    for name, column in DRAFT_COLUMNS:
        if name not in existing:
            op.add_column("telegram_expense_drafts", column())
    existing = _columns("transactions")
    for name, column in TRANSACTION_COLUMNS:
        if name not in existing:
            op.add_column("transactions", column())


def downgrade() -> None:
    existing = _columns("transactions")
    with op.batch_alter_table("transactions") as batch:
        for name, _column in reversed(TRANSACTION_COLUMNS):
            if name in existing:
                batch.drop_column(name)
    existing = _columns("telegram_expense_drafts")
    with op.batch_alter_table("telegram_expense_drafts") as batch:
        for name, _column in reversed(DRAFT_COLUMNS):
            if name in existing:
                batch.drop_column(name)
