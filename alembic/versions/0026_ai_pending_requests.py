"""Fila de mensagens recebidas com a DeepInfra fora do ar."""
from alembic import op
import sqlalchemy as sa

revision = "0026_ai_pending_requests"
down_revision = "0025_account_balance_adjustments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "ai_pending_requests" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "ai_pending_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("message_id", sa.Integer(),
                  sa.ForeignKey("telegram_conversation_messages.id", ondelete="CASCADE"), nullable=False),
        sa.Column("channel", sa.String(20), nullable=False, server_default="telegram"),
        sa.Column("prompt", sa.Text(), nullable=False),
        sa.Column("reference_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.String(200), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("processed_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("message_id", name="uq_ai_pending_requests_message_id"),
    )
    op.create_index("ix_ai_pending_requests_user_id", "ai_pending_requests", ["user_id"])
    op.create_index("ix_ai_pending_requests_status", "ai_pending_requests", ["status"])
    op.create_index("ix_ai_pending_requests_created_at", "ai_pending_requests", ["created_at"])


def downgrade() -> None:
    # drop_table remove os indices junto; dropar o indice do FK antes falha no MariaDB.
    if "ai_pending_requests" in sa.inspect(op.get_bind()).get_table_names():
        op.drop_table("ai_pending_requests")
