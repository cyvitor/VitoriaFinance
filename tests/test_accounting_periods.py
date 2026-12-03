from datetime import date

from app.database import SessionLocal
from app.models import AccountingPeriod, SystemAccount, Workspace
from app.services.accounting_periods import current_open_month, earliest_open_month


def _workspace_id() -> int:
    with SessionLocal() as db:
        account = SystemAccount(name='Test')
        db.add(account)
        db.flush()
        workspace = Workspace(system_account_id=account.id, name='Principal')
        db.add(workspace)
        db.commit()
        return workspace.id


def _close(db, workspace_id: int, year: int, month: int) -> None:
    db.add(AccountingPeriod(workspace_id=workspace_id, year=year, month=month, is_closed=True))


def test_earliest_open_month_falls_back_to_current_when_nothing_is_closed():
    workspace_id = _workspace_id()
    today = date(2026, 12, 3)
    with SessionLocal() as db:
        assert earliest_open_month(db, workspace_id, today) == (2026, 12)


def test_earliest_open_month_is_the_month_after_the_last_closing():
    workspace_id = _workspace_id()
    today = date(2026, 12, 3)
    with SessionLocal() as db:
        for month in range(1, 11):
            _close(db, workspace_id, 2026, month)
        db.commit()
        assert earliest_open_month(db, workspace_id, today) == (2026, 11)


def test_earliest_open_month_uses_current_when_previous_month_is_already_closed():
    workspace_id = _workspace_id()
    today = date(2026, 12, 3)
    with SessionLocal() as db:
        for month in range(1, 12):
            _close(db, workspace_id, 2026, month)
        db.commit()
        assert earliest_open_month(db, workspace_id, today) == (2026, 12)


def test_earliest_open_month_advances_when_every_month_until_today_is_closed():
    workspace_id = _workspace_id()
    today = date(2026, 12, 3)
    with SessionLocal() as db:
        for month in range(1, 13):
            _close(db, workspace_id, 2026, month)
        db.commit()
        assert earliest_open_month(db, workspace_id, today) == (2027, 1)


def test_earliest_open_month_keeps_previous_year_when_december_is_still_open():
    workspace_id = _workspace_id()
    today = date(2027, 1, 5)
    with SessionLocal() as db:
        for month in range(1, 12):
            _close(db, workspace_id, 2026, month)
        db.commit()
        assert earliest_open_month(db, workspace_id, today) == (2026, 12)


def test_current_open_month_still_prefers_the_calendar_month_when_it_is_open():
    workspace_id = _workspace_id()
    today = date(2026, 12, 3)
    with SessionLocal() as db:
        for month in range(1, 11):
            _close(db, workspace_id, 2026, month)
        db.commit()
        assert current_open_month(db, workspace_id, today) == (2026, 12)
        assert earliest_open_month(db, workspace_id, today) == (2026, 11)
