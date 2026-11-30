"""Midia (audio, foto, PDF) na fila de mensagens recebidas com a DeepInfra fora do ar."""
from alembic import op
import sqlalchemy as sa

revision = "0027_ai_pending_media"
down_revision = "0026_ai_pending_requests"
branch_labels = None
depends_on = None

COLUMNS = (
    ("kind", lambda: sa.Column("kind", sa.String(10), nullable=False, server_default="text")),
    ("media_key", lambda: sa.Column("media_key", sa.String(80), nullable=True)),
    ("media_mime", lambda: sa.Column("media_mime", sa.String(80), nullable=True)),
    ("media_name", lambda: sa.Column("media_name", sa.String(180), nullable=True)),
    ("caption", lambda: sa.Column("caption", sa.String(500), nullable=True)),
)


def _columns() -> set[str]:
    return {item["name"] for item in sa.inspect(op.get_bind()).get_columns("ai_pending_requests")}


def upgrade() -> None:
    existing = _columns()
    for name, column in COLUMNS:
        if name not in existing:
            op.add_column("ai_pending_requests", column())


def downgrade() -> None:
    existing = _columns()
    with op.batch_alter_table("ai_pending_requests") as batch:
        for name, _column in reversed(COLUMNS):
            if name in existing:
                batch.drop_column(name)
