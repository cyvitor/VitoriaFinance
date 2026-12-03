from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AccountingPeriod


def _shift_month(year: int, month: int, offset: int) -> tuple[int, int]:
    index = month - 1 + offset
    return year + index // 12, index % 12 + 1


def earliest_open_month(db: Session, workspace_id: int, today: date | None = None) -> tuple[int, int]:
    """Retorna o mês ainda em aberto: o seguinte ao último período fechado, até hoje.

    Se nenhum mês foi fechado, usa o mês corrente. Se todos os meses até hoje
    estiverem fechados, avança para o próximo período aberto, inclusive na
    virada do ano.
    """
    today = today or date.today()
    periods = db.scalars(select(AccountingPeriod).where(
        AccountingPeriod.workspace_id == workspace_id,
        AccountingPeriod.is_closed.is_(True),
    )).all()
    closed = {(period.year, period.month) for period in periods}
    last_closed = max(
        (key for key in closed if key <= (today.year, today.month)),
        default=None,
    )
    if last_closed is None:
        year, month = today.year, today.month
    else:
        year, month = _shift_month(last_closed[0], last_closed[1], 1)
        if (year, month) > (today.year, today.month):
            year, month = today.year, today.month
    for _ in range(24):
        if (year, month) not in closed:
            return year, month
        year, month = _shift_month(year, month, 1)
    return today.year, today.month


def current_open_month(db: Session, workspace_id: int, today: date | None = None) -> tuple[int, int]:
    """Usa a competência atual se estiver aberta; se estiver fechada, avança para a próxima aberta."""
    today = today or date.today()
    periods = db.scalars(select(AccountingPeriod).where(
        AccountingPeriod.workspace_id == workspace_id,
        AccountingPeriod.year == today.year,
        AccountingPeriod.month <= today.month,
    )).all()
    closed = {period.month for period in periods if period.is_closed}
    if today.month not in closed:
        return today.year, today.month
    for month in range(today.month + 1, 13):
        if month not in closed:
            return today.year, month
    return today.year, today.month
