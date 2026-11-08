from datetime import date, datetime, timedelta
from decimal import Decimal

from app.database import SessionLocal
from sqlalchemy import func, select
from app.models import Account, AccountRole, AccountType, AccountingPeriod, Card, Category, Financing, FinancingAmortization, MonthlyBudget, MonthlyBudgetOccurrence, Person, PersonType, SystemAccount, SystemSetting, User, UserPersonAccess, Workspace, WorkspaceMember, MemberRole, RecurrenceRule, RecurrenceOccurrence, Transaction, TransactionStatus, TransactionType
from app.security import hash_password, verify_password
from app.routers.web import earliest_open_month


def seed_test():
    with SessionLocal() as db:
        account = SystemAccount(name="VH")
        db.add(account); db.flush()
        user = User(system_account_id=account.id, username="vh", full_name="Vitor Hugo", password_hash=hash_password("123456"), is_super_admin=True, account_role=AccountRole.admin)
        workspace = Workspace(system_account_id=account.id, name="Principal")
        db.add_all([user, workspace]); db.flush()
        db.add(WorkspaceMember(user_id=user.id, workspace_id=workspace.id, role=MemberRole.admin)); db.commit()
        area = Person(workspace_id=workspace.id, name="Vitor", person_type=PersonType.personal)
        db.add(area); db.commit()
        return area.id


def test_health(client): assert client.get("/health").json()["status"] == "ok"


def test_web_smart_goals_can_be_created_and_tracked(client):
    person_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    deadline = date.today() + timedelta(days=84)
    page = client.get("/goals")
    assert page.status_code == 200 and "Converse com a Vitória" in page.text
    saved = client.post("/goals", data={"title": "Fazer uma viagem", "target_amount": "2400",
        "end_date": deadline.isoformat(), "person_id": str(person_id)}, follow_redirects=False)
    assert saved.status_code == 303 and saved.headers["location"] == "/goals"
    with SessionLocal() as db:
        from app.models import FinancialGoal
        goal = db.scalar(select(FinancialGoal))
        assert goal and goal.weekly_amount == Decimal("200.00")
        goal_id = goal.id
    client.post(f"/goals/{goal_id}/progress", data={"amount": "500"}, follow_redirects=False)
    with SessionLocal() as db:
        from app.models import FinancialGoal
        assert db.get(FinancialGoal, goal_id).saved_amount == Decimal("500.00")


def test_month_defaults_to_current_open_period(client):
    seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    page = client.get("/month")
    assert page.status_code == 200
    assert f'<span class="macro-month">{date.today().month:02d}</span>' in page.text
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        db.add_all([
            AccountingPeriod(workspace_id=workspace_id, year=2026, month=month, is_closed=True)
            for month in range(1, date.today().month)
        ])
        db.commit()
        assert earliest_open_month(db, workspace_id, date.today()) == (date.today().year, date.today().month)
        current = db.scalar(select(AccountingPeriod).where(AccountingPeriod.month == date.today().month))
        if current is None:
            current = AccountingPeriod(workspace_id=workspace_id, year=date.today().year,
                month=date.today().month, is_closed=True)
            db.add(current)
        else:
            current.is_closed = True
        db.commit()
        next_year = date.today().year + (1 if date.today().month == 12 else 0)
        next_month = 1 if date.today().month == 12 else date.today().month + 1
        assert earliest_open_month(db, workspace_id, date.today()) == (next_year, next_month)


def test_login_dashboard_and_change_password(client):
    seed_test()
    invalid = client.post("/login", data={"username": "vh", "password": "incorreta"})
    assert "Usuário ou senha inválidos" in invalid.text
    assert 'class="auth-alert ' in invalid.text
    response = client.post("/login", data={"username": "vh", "password": "123456"}, follow_redirects=False)
    assert response.status_code == 303
    assert client.get("/").status_code == 200
    response = client.post("/profile/password", data={"current_password":"123456", "new_password":"novasenha8", "confirm_password":"novasenha8"}, follow_redirects=False)
    assert response.status_code == 303


def test_area_selected_in_form_filters_accounts_cards_and_blocks_cross_area_post(client):
    vitor_id = seed_test()
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        admin = db.scalar(select(User).where(User.username == "vh"))
        nana = Person(workspace_id=workspace_id, name="Nana", person_type=PersonType.personal)
        db.add(nana); db.flush()
        vitor_account = Account(workspace_id=workspace_id, person_id=vitor_id, name="Conta Vitor", account_type=AccountType.checking)
        nana_account = Account(workspace_id=workspace_id, person_id=nana.id, name="Conta Nana", account_type=AccountType.checking)
        db.add_all([vitor_account, nana_account]); db.flush()
        db.add_all([
            Card(workspace_id=workspace_id, account_id=vitor_account.id, name="Cartão Vitor", closing_day=5, due_day=10),
            Card(workspace_id=workspace_id, account_id=nana_account.id, name="Cartão Nana", closing_day=5, due_day=10),
            Category(workspace_id=workspace_id, kind=TransactionType.income, parent_name="Receitas", name="Salário"),
        ])
        nana_user = User(system_account_id=admin.system_account_id, username="nana", full_name="Nana",
                         password_hash=hash_password("senha-nana-123"), account_role=AccountRole.member,
                         default_person_id=nana.id)
        db.add(nana_user); db.flush()
        db.add_all([
            WorkspaceMember(workspace_id=workspace_id, user_id=nana_user.id, role=MemberRole.editor),
            UserPersonAccess(user_id=nana_user.id, person_id=nana.id),
        ])
        db.commit()
        nana_id, vitor_account_id = nana.id, vitor_account.id

    client.post("/login", data={"username": "vh", "password": "123456"})
    response = client.post("/context/area", data={"person_id": str(nana_id), "return_to": "/transactions/new?kind=income"}, follow_redirects=False)
    assert response.status_code == 303
    form = client.get("/transactions/new?kind=income")
    assert f'value="{nana_id}" selected' in form.text
    assert f'data-area-id="{nana_id}">Conta Nana' in form.text
    assert f'data-area-id="{vitor_id}">Conta Vitor' in form.text
    blocked = client.post("/transactions/new", data={
        "transaction_type": "income", "description": "Teste", "amount": "10", "transaction_date": "2026-09-28",
        "status": "paid", "person_id": str(nana_id), "account_id": str(vitor_account_id), "category_id": "",
    }, follow_redirects=False)
    assert blocked.status_code == 403

    client.post("/logout")
    client.post("/login", data={"username": "nana", "password": "senha-nana-123"})
    nana_form = client.get("/transactions/new?kind=expense")
    assert "Conta Nana" in nana_form.text and "Cartão Nana" in nana_form.text
    assert "Conta Vitor" not in nana_form.text and "Cartão Vitor" not in nana_form.text
    card_form = client.get("/card-expenses/new")
    assert "Cartão Nana" in card_form.text and "Cartão Vitor" not in card_form.text
    for path in ("/recurring-incomes", "/fixed-expenses", "/financings", "/accounts", "/cards"):
        page = client.get(path)
        assert page.status_code == 200
        assert "Conta Vitor" not in page.text and "Cartão Vitor" not in page.text
    blocked_account = client.post("/accounts", data={
        "name": "Conta indevida", "bank_name": "", "account_type": "checking",
        "person_id": str(vitor_id), "initial_balance": "0", "color": "#6c5ce7",
    }, follow_redirects=False)
    assert blocked_account.status_code == 403


def test_read_only_area_can_be_viewed_but_not_changed(client):
    vitor_id = seed_test()
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        admin = db.scalar(select(User).where(User.username == "vh"))
        nana = Person(workspace_id=workspace_id, name="Nana", person_type=PersonType.personal)
        db.add(nana); db.flush()
        vitor_account = Account(workspace_id=workspace_id, person_id=vitor_id, name="Conta Vitor", account_type=AccountType.checking)
        nana_account = Account(workspace_id=workspace_id, person_id=nana.id, name="Conta Nana", account_type=AccountType.checking)
        category = Category(workspace_id=workspace_id, kind=TransactionType.income, parent_name="Receitas", name="Salário")
        db.add_all([vitor_account, nana_account, category]); db.flush()
        nana_user = User(system_account_id=admin.system_account_id, username="nana", full_name="Nana",
                         password_hash=hash_password("senha-nana-123"), account_role=AccountRole.member,
                         default_person_id=nana.id)
        db.add(nana_user); db.flush()
        db.add(WorkspaceMember(workspace_id=workspace_id, user_id=nana_user.id, role=MemberRole.editor))
        db.commit()
        nana_id, nana_user_id = nana.id, nana_user.id
        vitor_account_id, nana_account_id, category_id = vitor_account.id, nana_account.id, category.id

    client.post("/login", data={"username": "vh", "password": "123456"})
    saved = client.post(f"/account/users/{nana_user_id}/access", data={
        "area_access": [f"{nana_id}:write", f"{vitor_id}:read"],
    }, follow_redirects=True)
    assert f'value="{vitor_id}:read" selected' in saved.text
    assert f'value="{nana_id}:write" selected' in saved.text

    client.post("/logout")
    client.post("/login", data={"username": "nana", "password": "senha-nana-123"})
    form = client.get("/transactions/new?kind=income")
    assert "Conta Vitor" in form.text and "Conta Nana" in form.text
    assert f'data-writable-areas="{nana_id}"' in form.text
    blocked = client.post("/transactions/new", data={
        "transaction_type": "income", "description": "Consulta", "amount": "10",
        "transaction_date": "2026-09-30", "status": "paid", "person_id": str(vitor_id),
        "account_id": str(vitor_account_id), "category_id": str(category_id),
    }, follow_redirects=False)
    assert blocked.status_code == 403
    allowed = client.post("/transactions/new", data={
        "transaction_type": "income", "description": "Salario Nana", "amount": "20",
        "transaction_date": "2026-09-30", "status": "paid", "person_id": str(nana_id),
        "account_id": str(nana_account_id), "category_id": str(category_id),
    }, follow_redirects=False)
    assert allowed.status_code == 303
    blocked_account = client.post("/accounts", data={
        "name": "Nova de Vitor", "bank_name": "", "account_type": "checking",
        "person_id": str(vitor_id), "initial_balance": "0", "color": "#6c5ce7",
    }, follow_redirects=False)
    assert blocked_account.status_code == 403
    month = client.get("/month")
    assert "Fechar mês" not in month.text
    close = client.post("/month/close", data={"year": "2026", "month": "9"}, follow_redirects=True)
    assert "escrita em todas as áreas" in close.text


def test_account_admin_can_reset_user_password_to_default(client):
    seed_test()
    with SessionLocal() as db:
        admin = db.scalar(select(User).where(User.username == "vh"))
        target = User(system_account_id=admin.system_account_id, username="nana", full_name="Nana",
                      password_hash=hash_password("senha-antiga"), account_role=AccountRole.member)
        db.add(target); db.commit(); admin_id, target_id = admin.id, target.id
    client.post("/login", data={"username": "vh", "password": "123456"})
    page = client.get("/account/users")
    assert f'/account/users/{admin_id}/reset-password' not in page.text
    assert f'/account/users/{target_id}/reset-password' in page.text
    own = client.post(f"/account/users/{admin_id}/reset-password", follow_redirects=True)
    assert "Altere a própria senha em Meu perfil." in own.text
    with SessionLocal() as db:
        assert verify_password("123456", db.get(User, admin_id).password_hash)
    response = client.post(f"/account/users/{target_id}/reset-password", follow_redirects=True)
    assert "Senha de Nana redefinida para 123456" in response.text
    with SessionLocal() as db:
        target = db.get(User, target_id)
        assert verify_password("123456", target.password_hash)
    client.post("/logout")
    login = client.post("/login", data={"username": "nana", "password": "123456"}, follow_redirects=False)
    assert login.status_code == 303


def test_month_income_form_is_simplified_and_returns_to_selected_month(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        user = db.scalar(select(User).where(User.username == "vh"))
        user.default_person_id = area_id
        account = Account(
            workspace_id=workspace_id, person_id=area_id, name="C6",
            account_type=AccountType.checking,
        )
        category = Category(
            workspace_id=workspace_id, kind=TransactionType.income,
            parent_name="Receitas", name="PIX",
        )
        db.add_all([account, category]); db.commit()
        account_id, category_id = account.id, category.id

    page = client.get(
        "/transactions/new?kind=income&return_to=month&return_year=2026&return_month=7"
    )
    assert page.status_code == 200
    assert 'name="person_id"' in page.text
    assert f'value="{area_id}" selected' in page.text
    assert 'name="card_id"' not in page.text
    assert 'name="payment_method"' not in page.text

    response = client.post("/transactions/new", data={
        "transaction_type": "income", "description": "Central VT", "amount": "260.00",
        "transaction_date": "2026-07-29", "status": "paid",
        "account_id": str(account_id), "person_id": str(area_id),
        "category_id": str(category_id), "return_to": "month",
        "return_year": "2026", "return_month": "7",
    }, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/month?year=2026&month=7"
    month_page = client.get("/month?year=2026&month=7")
    assert "/transactions/new?kind=expense&return_to=month&return_year=2026&return_month=7" in month_page.text

    selected_month = client.post("/transactions/new", data={
        "transaction_type": "expense", "description": "Reserva de emergência", "amount": "600.00",
        "transaction_date": "2026-08-09", "status": "paid", "account_id": str(account_id),
        "person_id": str(area_id), "category_id": "", "card_id": "", "return_to": "month",
        "return_year": "2026", "return_month": "7",
    }, follow_redirects=False)
    assert selected_month.status_code == 303
    assert selected_month.headers["location"] == "/month?year=2026&month=7"
    with SessionLocal() as db:
        reserve = db.scalar(select(Transaction).where(Transaction.description == "Reserva de emergência"))
        assert reserve.transaction_date == date(2026, 8, 9)
        assert (reserve.competence_year, reserve.competence_month) == (2026, 7)

    blank_return = client.post("/transactions/new", data={
        "transaction_type": "expense", "description": "Despesa avulsa", "amount": "10.00",
        "transaction_date": "2026-08-09", "status": "paid", "account_id": str(account_id),
        "person_id": str(area_id), "category_id": "", "card_id": "", "return_to": "",
        "return_year": "", "return_month": "",
    }, follow_redirects=False)
    assert blank_return.status_code == 303
    assert blank_return.headers["location"] == "/transactions"


def test_monthly_budget_is_consumed_by_paid_and_pending_expenses(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        user_id = db.scalar(select(User.id).where(User.username == "vh"))
        category = Category(workspace_id=workspace_id, kind=TransactionType.expense,
                            parent_name="Alimentação", name="Padaria", color="#fdcb6e")
        db.add(category); db.flush(); category_id = category.id
        db.add_all([
            Transaction(workspace_id=workspace_id, transaction_type=TransactionType.expense,
                        description="Pão", amount=Decimal("30.00"), transaction_date=date(2026, 7, 5),
                        competence_year=2026, competence_month=7, status=TransactionStatus.paid,
                        person_id=area_id, category_id=category_id, created_by_id=user_id),
            Transaction(workspace_id=workspace_id, transaction_type=TransactionType.expense,
                        description="Café no crédito", amount=Decimal("15.00"), transaction_date=date(2026, 7, 8),
                        competence_year=2026, competence_month=7, status=TransactionStatus.pending,
                        person_id=area_id, category_id=category_id, payment_method="Crédito",
                        created_by_id=user_id),
        ])
        db.commit()
    response = client.post("/budgets", data={
        "person_id": str(area_id), "category_id": str(category_id),
        "amount": "100.00", "start_month": "2026-07", "include_in_projection": "true",
    }, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        budget = db.scalar(select(MonthlyBudget))
        assert budget.amount == Decimal("100.00")
        assert budget.include_in_projection is True
        budget_id = budget.id
    page = client.get("/month?year=2026&month=7")
    assert "ORÇAMENTO POR CATEGORIA" in page.text
    assert "Alimentação · Padaria" in page.text
    assert "R$ 55,00" in page.text
    assert "R$ 30,00" in page.text
    assert "R$ 15,00" in page.text
    assert "reserva orçamentária: R$ 55,00" in page.text
    # The month tab and the macro KPI use the same accumulated projected balance.
    assert page.text.count("R$ -100,00") >= 2
    release = client.post(f"/budgets/{budget_id}/month-release", data={"year": "2026", "month": "7"},
                          follow_redirects=False)
    assert release.status_code == 303
    released_page = client.get("/month?year=2026&month=7")
    assert "encerrado neste mês" in released_page.text
    assert "R$ 55,00 liberados" in released_page.text
    assert "reserva orçamentária: R$ 55,00" not in released_page.text
    future_page = client.get("/month?year=2026&month=8")
    assert "reserva orçamentária: R$ 100,00" in future_page.text
    client.post(f"/budgets/{budget_id}/month-reactivate", data={"year": "2026", "month": "7"})
    assert "reserva orçamentária: R$ 55,00" in client.get("/month?year=2026&month=7").text
    client.post(f"/budgets/{budget_id}/edit", data={
        "amount": "120.00", "start_month": "2026-07", "include_in_projection": "true",
    })
    with SessionLocal() as db:
        assert db.get(MonthlyBudget, budget_id).amount == Decimal("120.00")
    client.post(f"/budgets/{budget_id}/delete")
    with SessionLocal() as db:
        assert db.get(MonthlyBudget, budget_id).is_active is False


def test_close_month_can_release_remaining_budgets(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        user_id = db.scalar(select(User.id).where(User.username == "vh"))
        category = Category(workspace_id=workspace_id, kind=TransactionType.expense,
                            parent_name="Alimentação", name="Padaria", color="#fdcb6e")
        db.add(category); db.flush()
        db.add(MonthlyBudget(workspace_id=workspace_id, person_id=area_id, category_id=category.id,
                             amount=Decimal("100.00"), start_year=2026, start_month=8,
                             include_in_projection=True, created_by_id=user_id))
        db.commit()
    response = client.post("/month/close", data={
        "year": "2026", "month": "8", "release_budget_remaining": "true",
    }, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        occurrence = db.scalar(select(MonthlyBudgetOccurrence))
        assert occurrence.status == "released"
        assert occurrence.released_amount == Decimal("100.00")
    page = client.get("/month?year=2026&month=8")
    assert "encerrado neste mês" in page.text


def test_future_month_starts_with_previous_month_projected_balance(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        user_id = db.scalar(select(User.id).where(User.username == "vh"))
        db.add_all([
            Transaction(workspace_id=workspace_id, transaction_type=TransactionType.income,
                        description="Saldo de agosto", amount=Decimal("100.00"),
                        transaction_date=date(2026, 8, 1), competence_year=2026, competence_month=8,
                        status=TransactionStatus.paid, person_id=area_id, created_by_id=user_id),
            Transaction(workspace_id=workspace_id, transaction_type=TransactionType.income,
                        description="Previsão de agosto", amount=Decimal("50.00"),
                        transaction_date=date(2026, 8, 2), competence_year=2026, competence_month=8,
                        status=TransactionStatus.pending, person_id=area_id, created_by_id=user_id),
            Transaction(workspace_id=workspace_id, transaction_type=TransactionType.income,
                        description="Previsão de setembro", amount=Decimal("25.00"),
                        transaction_date=date(2026, 9, 1), competence_year=2026, competence_month=9,
                        status=TransactionStatus.pending, person_id=area_id, created_by_id=user_id),
        ])
        db.commit()
    page = client.get("/month?year=2026&month=9")
    assert "Saldo inicial" in page.text
    assert "R$ 150,00" in page.text
    assert "R$ 175,00" in page.text


def test_recurring_income_monthly_confirmation_skip_and_delete(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    response = client.post("/recurring-incomes", data={
        "description": "Salário", "amount": "1000.00", "account_id": "",
        "person_id": str(area_id), "category_id": "",
    }, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        assert db.scalar(select(func.count(RecurrenceRule.id))) == 1
        assert db.scalar(select(func.count(Transaction.id))) == 0
        rule_id = db.scalar(select(RecurrenceRule.id))
        db.get(RecurrenceRule, rule_id).created_at = datetime(2026, 1, 1)
        db.commit()
    month = client.get("/month?year=2026&month=7")
    assert month.status_code == 200
    assert "Não receber neste mês" in month.text
    assert "R$ 1.000,00" in month.text
    response = client.post(f"/recurrences/{rule_id}/confirm", data={"year": "2026", "month": "7", "confirmed_amount": "1050.25"}, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        assert db.scalar(select(func.count(Transaction.id))) == 1
        assert db.scalar(select(RecurrenceOccurrence.status)) == "confirmed"
        assert db.scalar(select(Transaction.amount)) == Decimal("1050.25")
    response = client.post(f"/recurrences/{rule_id}/skip", data={"year": "2026", "month": "8"}, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        assert db.scalar(select(RecurrenceOccurrence.status).where(RecurrenceOccurrence.month == 8)) == "skipped"
    response = client.post(f"/recurring-incomes/{rule_id}/delete", follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        assert db.get(RecurrenceRule, rule_id).is_active is False
        assert db.scalar(select(func.count(Transaction.id))) == 1
    september = client.get("/month?year=2026&month=9")
    assert "Não receber neste mês" not in september.text


def test_recurring_income_can_be_edited_without_changing_confirmed_history(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        user_id = db.scalar(select(User.id).where(User.username == "vh"))
        category = Category(workspace_id=workspace_id, kind=TransactionType.income,
                            parent_name="Receitas", name="Salário", color="#00b894")
        account = Account(workspace_id=workspace_id, person_id=area_id, name="Conta salário",
                          account_type=AccountType.checking)
        rule = RecurrenceRule(workspace_id=workspace_id, transaction_type=TransactionType.income,
                              frequency="monthly", description="Salário", amount=Decimal("1000.00"),
                              person_id=area_id, created_by_id=user_id, is_active=True)
        db.add_all([category, account, rule]); db.flush()
        confirmed = Transaction(workspace_id=workspace_id, transaction_type=TransactionType.income,
            description="Salário", amount=Decimal("1000.00"), transaction_date=date(2026, 7, 5),
            competence_year=2026, competence_month=7, status=TransactionStatus.paid,
            person_id=area_id, recurrence_rule_id=rule.id, created_by_id=user_id)
        db.add(confirmed); db.commit()
        category_id, account_id, rule_id, confirmed_id = category.id, account.id, rule.id, confirmed.id
    page = client.get("/recurring-incomes")
    assert "Editar receita recorrente" in page.text
    response = client.post(f"/recurring-incomes/{rule_id}/edit", data={
        "description": "Salário líquido", "amount": "1125.50", "account_id": str(account_id),
        "person_id": str(area_id), "category_id": str(category_id), "notes": "Novo acordo",
    }, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        edited = db.get(RecurrenceRule, rule_id)
        historical = db.get(Transaction, confirmed_id)
        assert edited.description == "Salário líquido" and edited.amount == Decimal("1125.50")
        assert edited.account_id == account_id and edited.category_id == category_id
        assert historical.description == "Salário" and historical.amount == Decimal("1000.00")


def test_fixed_expense_inline_confirm_and_skip(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        account = Account(workspace_id=workspace_id, person_id=area_id, name="Conta", account_type=AccountType.checking)
        db.add(account); db.commit(); account_id = account.id
    response = client.post("/fixed-expenses", data={
        "description": "Aluguel", "amount": "750.00", "account_id": "",
        "person_id": str(area_id), "category_id": "",
    }, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        rule = db.scalar(select(RecurrenceRule).where(RecurrenceRule.transaction_type == TransactionType.expense))
        rule_id = rule.id
        rule.created_at = datetime(2026, 1, 1)
        db.commit()
    month = client.get("/month?year=2026&month=7")
    assert "Aluguel" in month.text
    assert "Confirmar pagamento" in month.text
    assert "Não pagar neste mês" in month.text
    response = client.post(f"/recurrences/{rule_id}/confirm", data={"year": "2026", "month": "7", "confirmed_amount": "732.45", "payment_source": f"account:{account_id}"}, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        tx = db.scalar(select(Transaction).where(Transaction.recurrence_rule_id == rule_id))
        assert tx.transaction_type == TransactionType.expense
        assert tx.amount == Decimal("732.45")


def test_fixed_expense_category_can_be_edited(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        category = Category(workspace_id=workspace_id, kind=TransactionType.expense,
                            parent_name="Moradia", name="Aluguel", color="#6c5ce7")
        rule = RecurrenceRule(workspace_id=workspace_id, frequency="monthly",
                              transaction_type=TransactionType.expense, description="Moradia",
                              amount=Decimal("750.00"), person_id=area_id, is_active=True)
        db.add_all([category, rule]); db.commit(); category_id = category.id; rule_id = rule.id
    page = client.get("/fixed-expenses")
    assert "Editar despesa fixa" in page.text and "Categoria" in page.text
    response = client.post(f"/fixed-expenses/{rule_id}/edit", data={
        "description": "Aluguel residencial", "amount": "760.00", "category_id": str(category_id),
    }, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        edited = db.get(RecurrenceRule, rule_id)
        assert edited.category_id == category_id
        assert edited.description == "Aluguel residencial"


def test_fixed_expense_partial_payment_keeps_remaining_and_uses_card(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        account = Account(workspace_id=workspace_id, person_id=area_id, name="C6 Conta", account_type=AccountType.checking)
        db.add(account); db.flush()
        card = Card(workspace_id=workspace_id, account_id=account.id, name="C6")
        db.add(card); db.commit(); card_id = card.id
    client.post("/fixed-expenses", data={"description":"Mercado", "amount":"400.00",
        "account_id":"", "person_id":str(area_id), "category_id":""})
    with SessionLocal() as db:
        rule_id = db.scalar(select(RecurrenceRule.id))
    response = client.post(f"/recurrences/{rule_id}/confirm", data={"year":"2026", "month":"7",
        "confirmed_amount":"150.00", "payment_source":f"card:{card_id}", "settlement_mode":"partial",
        "confirmed_description":"Compra rápida", "paid_on":"2026-07-15", "confirmed_notes":"Itens que faltavam"},
        follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        tx = db.scalar(select(Transaction))
        occurrence = db.scalar(select(RecurrenceOccurrence))
        assert tx.card_id == card_id and tx.status == TransactionStatus.pending
        assert tx.payment_method == "Crédito"
        assert tx.description == "Compra rápida" and tx.transaction_date.isoformat() == "2026-07-15"
        assert tx.notes == "Itens que faltavam"
        assert occurrence.status == "partial" and occurrence.remaining_amount == Decimal("250.00")
    month = client.get("/month?year=2026&month=7")
    assert "R$ 250,00" in month.text


def test_financing_creates_monthly_installment_and_advances_when_paid(client):
    area_id = seed_test()
    client.post("/login", data={"username":"vh", "password":"123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        account = Account(workspace_id=workspace_id, person_id=area_id, name="Conta", account_type=AccountType.checking)
        db.add(account); db.commit(); account_id = account.id
    response = client.post("/financings", data={"description":"Imóvel", "paid_installments":"162",
        "total_installments":"360", "installment_amount":"1097.16", "person_id":str(area_id),
        "account_id":str(account_id), "category_id":"", "financed_amount":"114000.00",
        "outstanding_balance":"85081.93", "nominal_interest_rate":"7.66", "institution":"",
        "due_day":"", "notes":""}, follow_redirects=False)
    assert response.status_code == 303
    page = client.get("/financings")
    assert "198" in page.text and "85.081,93" in page.text
    assert 'href="/financings" class="active"' in page.text
    with SessionLocal() as db:
        financing = db.scalar(select(Financing)); rule_id = financing.recurrence_rule_id; financing_id = financing.id
        assert financing.paid_installments == 162 and financing.total_installments == 360
    detail = client.get(f"/financings/{financing_id}")
    assert detail.status_code == 200 and "Histórico de amortizações" in detail.text
    response = client.post(f"/financings/{financing_id}/edit", data={
        "description":"Imóvel residencial", "person_id":str(area_id), "institution":"Caixa",
        "account_id":str(account_id), "category_id":"", "financed_amount":"114000.00",
        "nominal_interest_rate":"7.50", "due_day":"10", "start_date":"2020-01-10",
        "notes":"Contrato atualizado",
    }, follow_redirects=False)
    assert response.status_code == 303
    response = client.post(f"/financings/{financing_id}/amortize", data={
        "amortization_date":"2026-07-20", "amortized_amount":"10000.00",
        "new_outstanding_balance":"74000.00", "strategy":"reduce_both",
        "remaining_installments":"120", "new_installment_amount":"900.00",
        "notes":"Uso de FGTS",
    }, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        financing = db.get(Financing, financing_id)
        rule = db.get(RecurrenceRule, rule_id)
        history = db.scalar(select(FinancingAmortization))
        assert financing.description == "Imóvel residencial" and financing.institution == "Caixa"
        assert financing.outstanding_balance == Decimal("74000.00")
        assert financing.total_installments == 282 and financing.installment_amount == Decimal("900.00")
        assert rule.amount == Decimal("900.00") and "163/282" in rule.description
        assert history.amortized_amount == Decimal("10000.00") and history.source == "web"
        assert history.previous_total_installments == 360 and history.new_total_installments == 282
    history_page = client.get(f"/financings/{financing_id}")
    assert "Uso de FGTS" in history_page.text and "R$ 10.000,00" in history_page.text
    client.post(f"/recurrences/{rule_id}/confirm", data={"year":"2026", "month":"7",
        "confirmed_amount":"900.00", "payment_source":f"account:{account_id}"})
    with SessionLocal() as db:
        assert db.scalar(select(Financing.paid_installments)) == 163


def test_account_admin_grants_only_selected_areas(client):
    first_area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    client.post("/people", data={"name": "Casal", "person_type": "shared"})
    response = client.post("/account/users", data={
        "username": "esposa", "full_name": "Esposa", "password": "abcdef",
        "account_role": "member", "area_access": f"{first_area_id}:write",
    }, follow_redirects=False)
    assert response.status_code == 303
    client.post("/logout")
    assert client.post("/login", data={"username": "esposa", "password": "abcdef"}).status_code == 200
    areas = client.get("/people")
    assert "Vitor" in areas.text
    assert "Casal" not in areas.text


def test_new_area_becomes_default_and_can_be_changed(client):
    first_area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    client.post("/people", data={"name": "Casal", "person_type": "shared"})
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.username == "vh"))
        casal = db.scalar(select(Person).where(Person.name == "Casal"))
        assert user.default_person_id == casal.id
    client.post(f"/people/{first_area_id}/default")
    with SessionLocal() as db:
        assert db.scalar(select(User.default_person_id).where(User.username == "vh")) == first_area_id


def test_financial_analysis_groups_confirmed_items_by_competence(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        user_id = db.scalar(select(User.id).where(User.username == "vh"))
        target_month = (date.today().month - 2) % 12 + 1
        target_year = date.today().year if date.today().month > 1 else date.today().year - 1
        db.add(Transaction(
            workspace_id=workspace_id, transaction_type=TransactionType.income,
            description="Salário de julho confirmado em agosto", amount=Decimal("4267.00"),
            transaction_date=date(target_year, target_month, 6), competence_year=target_year, competence_month=target_month,
            status=TransactionStatus.paid, person_id=area_id, created_by_id=user_id,
        ))
        db.commit()
    page = client.get("/analysis?history=3")
    assert page.status_code == 200
    assert "data:[0.0,4267.0,0.0]" in page.text.replace(" ", "")


def test_credit_and_debit_card_expenses_are_grouped_and_detailed(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        category = Category(workspace_id=workspace_id, kind=TransactionType.expense,
                            parent_name="Alimentação", name="Mercado", color="#00b894")
        db.add(category); db.flush(); category_id = category.id
        account = Account(workspace_id=workspace_id, person_id=area_id, name="C6 Conta", account_type=AccountType.checking)
        db.add(account); db.flush()
        card = Card(workspace_id=workspace_id, account_id=account.id, name="C6", closing_day=5, due_day=12)
        db.add(card); db.commit(); card_id = card.id; account_id = account.id
    common = {"transaction_type":"expense", "transaction_date":"2026-07-04", "description":"Compra",
              "amount":"100.00", "person_id":str(area_id), "account_id":str(account_id),
              "card_id":str(card_id), "category_id":"", "notes":""}
    client.post("/transactions/new", data={**common, "status":"paid", "payment_method":"Crédito"})
    client.post("/transactions/new", data={**common, "description":"Mercado", "amount":"50.00", "status":"pending", "payment_method":"Débito"})
    with SessionLocal() as db:
        statuses = {item.payment_method: item.status for item in db.scalars(select(Transaction)).all()}
        assert statuses["Crédito"] == TransactionStatus.pending
        assert statuses["Débito"] == TransactionStatus.paid
    month = client.get("/month?year=2026&month=7")
    assert "Cartão Crédito C6" in month.text
    assert "Cartão Débito C6" in month.text
    detail = client.get(f"/cards/{card_id}?year=2026&month=7")
    assert "Compra" in detail.text and "Mercado" in detail.text
    assert 'name="invoice_month"' in detail.text
    assert "Valor: maior para menor" in detail.text
    assert "Data/hora: recentes" in detail.text
    assert 'data-sort-target="creditExpenses"' in detail.text
    analytic = client.get(f"/cards/{card_id}?year=2026&month=7&view=analytic")
    assert "Gastos agrupados" in analytic.text and "Analítica" in analytic.text and "Detalhada" in analytic.text
    analysis = client.get("/analysis?history=12&horizon=24")
    assert analysis.status_code == 200
    assert "Análise financeira" in analysis.text
    assert "Gastos no crédito" in analysis.text
    assert "Projeção de saldo" in analysis.text
    empty_area_analysis = client.get("/analysis?history=3&horizon=60&area_id=")
    assert empty_area_analysis.status_code == 200
    assert "Análise financeira" in empty_area_analysis.text
    assert "Gasto no cartão" in client.get("/").text
    monthly_analysis = client.get("/monthly-analysis?year=2026&month=7")
    assert monthly_analysis.status_code == 200
    assert "Análise mensal" in monthly_analysis.text
    assert "Comprometimento da renda" in monthly_analysis.text
    assert "Sem categoria" in monthly_analysis.text
    assert client.get("/monthly-analysis?year=2026&month=7&area_id=").status_code == 200
    response = client.post("/card-expenses/new", data={
        "card_id": str(card_id), "description": "Notebook", "amount": "100.00",
        "payment_method": "Crédito", "purchase_type": "installments", "installments": "3",
        "category_id": str(category_id), "purchase_date": "2026-07-14",
    }, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].endswith("&view=detailed")
    with SessionLocal() as db:
        parcels = db.scalars(select(Transaction).where(Transaction.description.like("Notebook%"))).all()
        assert len(parcels) == 3
        assert sum((item.amount for item in parcels), Decimal(0)) == Decimal("100.00")
        assert all(item.status == TransactionStatus.pending for item in parcels)
        assert all(item.category_id == category_id for item in parcels)
        assert [(item.competence_year, item.competence_month) for item in parcels] == [(2026, 7), (2026, 8), (2026, 9)]
        first_parcel_id = parcels[0].id
    open_invoice = client.post("/card-expenses/new", data={
        "card_id": str(card_id), "description": "Compra antes do fechamento", "amount": "20.00",
        "payment_method": "Crédito", "purchase_type": "cash", "installments": "1",
        "category_id": str(category_id), "purchase_date": "2026-08-02",
    }, follow_redirects=False)
    assert "year=2026&month=7" in open_invoice.headers["location"]
    with SessionLocal() as db:
        before_close = db.scalar(select(Transaction).where(Transaction.description == "Compra antes do fechamento"))
        assert (before_close.competence_year, before_close.competence_month) == (2026, 7)
    close_response = client.post(f"/cards/{card_id}/confirm", data={"year": "2026", "month": "7"}, follow_redirects=False)
    assert close_response.status_code == 303
    closed_page = client.get(f"/cards/{card_id}?year=2026&month=7")
    assert "Fechada" in closed_page.text and "Reabrir fatura" in closed_page.text
    next_invoice = client.post("/card-expenses/new", data={
        "card_id": str(card_id), "description": "Compra após fechamento", "amount": "25.00",
        "payment_method": "Crédito", "purchase_type": "cash", "installments": "1",
        "category_id": str(category_id), "purchase_date": "2026-07-20",
    }, follow_redirects=False)
    assert "year=2026&month=8" in next_invoice.headers["location"]
    with SessionLocal() as db:
        later = db.scalar(select(Transaction).where(Transaction.description == "Compra após fechamento"))
        assert (later.competence_year, later.competence_month) == (2026, 8)
    response = client.post(f"/cards/{card_id}/expenses/{first_parcel_id}/edit", data={
        "description": "Notebook ajustado", "amount": "34.00", "category_id": str(category_id),
        "transaction_date": "2026-08-02", "invoice_month": "2026-09",
    }, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        edited = db.get(Transaction, first_parcel_id)
        assert edited.description == "Notebook ajustado"
        assert edited.amount == Decimal("34.00")
        assert edited.transaction_date.isoformat() == "2026-08-02"
        assert (edited.competence_year, edited.competence_month) == (2026, 9)
        assert edited.status == TransactionStatus.pending


def test_confirmed_month_transaction_can_be_edited_and_deleted(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        user_id = db.scalar(select(User.id).where(User.username == "vh"))
        category = Category(workspace_id=workspace_id, kind=TransactionType.expense,
                            parent_name="Moradia", name="Energia", color="#fdcb6e")
        source = Account(workspace_id=workspace_id, person_id=area_id, name="Caixa",
                         account_type=AccountType.checking)
        new_source = Account(workspace_id=workspace_id, person_id=area_id, name="NU",
                             account_type=AccountType.checking)
        rule = RecurrenceRule(workspace_id=workspace_id, transaction_type=TransactionType.expense,
                              frequency="monthly", description="Energia", amount=Decimal("120.00"),
                              person_id=area_id, created_by_id=user_id, is_active=True,
                              created_at=datetime(2026, 1, 1))
        db.add_all([category, source, new_source, rule]); db.flush()
        tx = Transaction(workspace_id=workspace_id, transaction_type=TransactionType.expense,
                         description="Energia", amount=Decimal("120.00"), transaction_date=date(2026, 8, 7),
                         competence_year=2026, competence_month=7, status=TransactionStatus.paid,
                         person_id=area_id, account_id=source.id, category_id=category.id,
                         recurrence_rule_id=rule.id,
                         created_by_id=user_id)
        db.add(tx); db.flush()
        occurrence = RecurrenceOccurrence(recurrence_rule_id=rule.id, year=2026, month=7,
                                          status="confirmed", transaction_id=tx.id)
        db.add(occurrence); db.commit(); tx_id = tx.id; category_id = category.id; rule_id = rule.id
        new_source_id = new_source.id
    page = client.get("/month?year=2026&month=7")
    assert f'data-bs-target="#manageTransaction{tx_id}"' in page.text
    assert 'name="competence_month" value="2026-07"' in page.text
    assert 'name="account_id"' in page.text
    assert "Editar lançamento" in page.text
    response = client.post(f"/transactions/{tx_id}/edit", data={
        "description": "Energia ajustada", "amount": "127.45", "transaction_date": "2026-08-08",
        "competence_month": "2026-07", "account_id": str(new_source_id),
        "category_id": str(category_id), "notes": "Leitura corrigida", "return_year": "2026",
        "return_month": "7",
    }, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/month?year=2026&month=7"
    with SessionLocal() as db:
        edited = db.get(Transaction, tx_id)
        assert edited.description == "Energia ajustada" and edited.amount == Decimal("127.45")
        assert edited.notes == "Leitura corrigida"
        assert edited.transaction_date == date(2026, 8, 8)
        assert (edited.competence_year, edited.competence_month) == (2026, 7)
        assert edited.account_id == new_source_id
    response = client.post(f"/transactions/{tx_id}/delete", data={
        "return_year": "2026", "return_month": "7",
    }, follow_redirects=False)
    assert response.headers["location"] == "/month?year=2026&month=7"
    with SessionLocal() as db:
        assert db.get(Transaction, tx_id) is None
        assert db.scalar(select(RecurrenceOccurrence).where(
            RecurrenceOccurrence.recurrence_rule_id == rule_id,
            RecurrenceOccurrence.year == 2026, RecurrenceOccurrence.month == 7,
        )) is None
    assert "Confirmar pagamento" in client.get("/month?year=2026&month=7").text


def test_confirmed_income_status_can_be_changed_to_pending(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        user_id = db.scalar(select(User.id).where(User.username == "vh"))
        account = Account(workspace_id=workspace_id, person_id=area_id, name="Conta salário",
                          account_type=AccountType.checking)
        category = Category(workspace_id=workspace_id, kind=TransactionType.income,
                            parent_name="Receitas", name="Salário", color="#00b894")
        db.add_all([account, category]); db.flush()
        income = Transaction(
            workspace_id=workspace_id, transaction_type=TransactionType.income,
            description="Salário", amount=Decimal("1500.00"), transaction_date=date(2026, 8, 5),
            competence_year=2026, competence_month=8, status=TransactionStatus.paid,
            person_id=area_id, account_id=account.id, category_id=category.id,
            created_by_id=user_id,
        )
        db.add(income); db.commit()
        income_id, account_id, category_id = income.id, account.id, category.id
    page = client.get("/month?year=2026&month=8")
    assert 'name="status"' in page.text
    assert "Recebida</option>" in page.text
    assert "A receber</option>" in page.text
    response = client.post(f"/transactions/{income_id}/edit", data={
        "description": "Salário", "amount": "1500.00", "transaction_date": "2026-08-05",
        "competence_month": "2026-08", "status": "pending", "account_id": str(account_id),
        "category_id": str(category_id), "notes": "", "return_year": "2026", "return_month": "8",
    }, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        assert db.get(Transaction, income_id).status == TransactionStatus.pending
    pending_page = client.get("/month?year=2026&month=8")
    assert f'action="/transactions/{income_id}/confirm"' in pending_page.text


def _pending_month_expense(area_id, **extra):
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        user_id = db.scalar(select(User.id).where(User.username == "vh"))
        source = Account(workspace_id=workspace_id, person_id=area_id, name="Caixa",
                         account_type=AccountType.checking)
        other = Person(workspace_id=workspace_id, name="Outra", person_type=PersonType.personal)
        db.add_all([source, other]); db.flush()
        foreign = Account(workspace_id=workspace_id, person_id=other.id, name="Alheia",
                          account_type=AccountType.checking)
        category = Category(workspace_id=workspace_id, kind=TransactionType.expense,
                            parent_name="Moradia", name=f"Internet {db.scalar(select(func.count(Category.id)))}", color="#fdcb6e")
        db.add_all([foreign, category]); db.flush()
        tx = Transaction(workspace_id=workspace_id, transaction_type=TransactionType.expense,
                         description="Internet", amount=Decimal("99.90"), transaction_date=date(2026, 8, 10),
                         competence_year=2026, competence_month=8, status=TransactionStatus.pending,
                         person_id=area_id, created_by_id=user_id, **extra)
        db.add(tx); db.commit()
        return tx.id, source.id, foreign.id, category.id, workspace_id


def test_month_pending_transaction_has_check_and_cross_with_review_modals(client):
    area_id = seed_test(); client.post("/login", data={"username": "vh", "password": "123456"})
    tx_id, *_ = _pending_month_expense(area_id)
    page = client.get("/month?year=2026&month=8").text
    assert f'data-bs-target="#confirmTransaction{tx_id}"' in page
    assert f'data-bs-target="#deleteTransaction{tx_id}"' in page
    assert f'id="confirmTransaction{tx_id}"' in page and f'action="/transactions/{tx_id}/confirm"' in page
    assert f'id="deleteTransaction{tx_id}"' in page and f'action="/transactions/{tx_id}/delete"' in page
    assert "Confirmar lançamento" in page and "Excluir lançamento?" in page
    assert 'class="status-pending"' not in page


def test_month_pending_transaction_confirms_with_edited_information(client):
    area_id = seed_test(); client.post("/login", data={"username": "vh", "password": "123456"})
    tx_id, source_id, foreign_id, category_id, _ = _pending_month_expense(area_id)
    month_page = {"referer": "http://testserver/month?year=2026&month=8"}
    # Conta de outra área é recusada e o lançamento continua pendente.
    response = client.post(f"/transactions/{tx_id}/confirm", data={
        "edited": "1", "description": "Internet", "amount": "99.90", "transaction_date": "2026-08-10",
        "account_id": str(foreign_id), "category_id": "", "notes": "",
    }, headers=month_page, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/month?year=2026&month=8"
    with SessionLocal() as db:
        assert db.get(Transaction, tx_id).status == TransactionStatus.pending
    response = client.post(f"/transactions/{tx_id}/confirm", data={
        "edited": "1", "description": "Internet fibra", "amount": "109.90", "transaction_date": "2026-08-12",
        "account_id": str(source_id), "category_id": str(category_id), "notes": "Reajuste",
    }, headers=month_page, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/month?year=2026&month=8"
    with SessionLocal() as db:
        tx = db.get(Transaction, tx_id)
        assert tx.status == TransactionStatus.paid
        assert (tx.description, tx.amount, tx.transaction_date) == ("Internet fibra", Decimal("109.90"), date(2026, 8, 12))
        assert (tx.account_id, tx.category_id, tx.notes) == (source_id, category_id, "Reajuste")
        assert (tx.competence_year, tx.competence_month) == (2026, 8)


def test_month_pending_transaction_confirm_moves_to_next_open_month_and_plain_confirm_still_works(client):
    area_id = seed_test(); client.post("/login", data={"username": "vh", "password": "123456"})
    tx_id, source_id, _, _, workspace_id = _pending_month_expense(area_id)
    with SessionLocal() as db:
        db.add(AccountingPeriod(workspace_id=workspace_id, year=2026, month=8, is_closed=True)); db.commit()
    response = client.post(f"/transactions/{tx_id}/confirm", data={
        "edited": "1", "description": "Internet", "amount": "99.90", "transaction_date": "2026-08-10",
        "account_id": str(source_id), "category_id": "", "notes": "",
    }, headers={"referer": "http://testserver/month?year=2026&month=8"}, follow_redirects=False)
    assert response.headers["location"] == "/month?year=2026&month=9"
    with SessionLocal() as db:
        tx = db.get(Transaction, tx_id)
        assert tx.status == TransactionStatus.paid and (tx.competence_year, tx.competence_month) == (2026, 9)
    # Sem o campo "edited" o comportamento anterior (confirmar sem alterar nada) continua igual.
    other_id, *_ = _pending_month_expense(area_id)
    response = client.post(f"/transactions/{other_id}/confirm", follow_redirects=False,
                           headers={"referer": "http://testserver/month?year=2026&month=10"})
    assert response.headers["location"] == "/month?year=2026&month=10"
    with SessionLocal() as db:
        other = db.get(Transaction, other_id)
        assert other.status == TransactionStatus.paid and other.description == "Internet"


def test_month_pending_transaction_cross_deletes_and_returns_to_month(client):
    area_id = seed_test(); client.post("/login", data={"username": "vh", "password": "123456"})
    tx_id, *_ = _pending_month_expense(area_id)
    response = client.post(f"/transactions/{tx_id}/delete", data={"return_year": "2026", "return_month": "8"},
                           follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/month?year=2026&month=8"
    with SessionLocal() as db:
        assert db.get(Transaction, tx_id) is None


def test_superadmin_creates_account_and_lists_deepinfra_models(client, monkeypatch):
    seed_test(); client.post("/login", data={"username": "vh", "password": "123456"})
    response = client.post("/system/accounts", data={
        "account_name":"Amigo", "is_super_account":"on", "admin_name":"João",
        "admin_username":"joao", "admin_password":"123456",
    }, follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        account = db.scalar(select(SystemAccount).where(SystemAccount.name == "Amigo"))
        admin = db.scalar(select(User).where(User.username == "joao"))
        assert account.is_super_account is True
        assert admin.account_role == AccountRole.admin and admin.is_super_admin is False
        friend_workspace = db.scalar(select(Workspace).where(Workspace.system_account_id == account.id))
        assert db.scalar(select(func.count(Category.id)).where(Category.workspace_id == friend_workspace.id)) == 82
        account_id = account.id
    client.post("/logout")
    client.post("/login", data={"username":"joao", "password":"123456"})
    assert client.get("/system/accounts").status_code == 200
    assert client.get("/system/settings").status_code == 200
    client.post("/logout"); client.post("/login", data={"username":"vh", "password":"123456"})
    client.post("/system/settings", data={"deepinfra_api_key":"secret", "deepinfra_model":"", "telegram_bot_token":"",
        "audio_transcription_model": "openai/whisper-large-v3-turbo",
        "audio_generation_model": "tts-model", "image_recognition_model": "vision-model"})
    with SessionLocal() as db:
        settings = {row.key: row.value for row in db.scalars(select(SystemSetting)).all()}
        assert settings["audio_transcription_model"] == "openai/whisper-large-v3-turbo"
        assert settings["audio_generation_model"] == "tts-model"
        assert settings["image_recognition_model"] == "vision-model"
    class FakeResponse:
        def raise_for_status(self): return None
        def json(self): return {"data":[{"id":"meta-llama/Llama-3"},{"id":"deepseek-ai/DeepSeek-V3"}]}
    monkeypatch.setattr("app.routers.web.httpx.get", lambda *args, **kwargs: FakeResponse())
    response = client.get("/system/deepinfra/models")
    assert response.status_code == 200 and "deepseek-ai/DeepSeek-V3" in response.json()["models"]
    with SessionLocal() as db:
        assert db.scalar(select(SystemSetting.value).where(SystemSetting.key == "deepinfra_models")) is None
        vh_account_id = db.scalar(select(SystemAccount.id).where(SystemAccount.name == "VH"))
    client.post("/system/settings", data={
        "deepinfra_api_key":"", "deepinfra_model":"deepseek-ai/DeepSeek-V3",
        "telegram_bot_token":"123456789:abcdefghijklmnopqrstuvwxyzABCDE",
    })
    class FakeChatResponse:
        def raise_for_status(self): return None
        def json(self): return {"choices":[{"message":{"content":"OK"}}]}
    monkeypatch.setattr("app.routers.web.httpx.post", lambda *args, **kwargs: FakeChatResponse())
    assert client.post("/system/deepinfra/test", follow_redirects=False).status_code == 303
    class FakeTelegramResponse:
        def raise_for_status(self): return None
        def json(self): return {"ok":True,"result":{"username":"VitoriaBot"}}
    monkeypatch.setattr("app.routers.web.httpx.get", lambda *args, **kwargs: FakeTelegramResponse())
    assert client.post("/system/telegram/test", follow_redirects=False).status_code == 303
    # A própria conta não pode ser desativada.
    client.post(f"/system/accounts/{vh_account_id}/edit", data={
        "account_name":"VH", "is_super_account":"on",
    })
    with SessionLocal() as db:
        assert db.get(SystemAccount, vh_account_id).is_active is True
    # Outra conta pode ser desativada e seus usuários deixam de autenticar.
    client.post(f"/system/accounts/{account_id}/edit", data={
        "account_name":"Amigo", "is_super_account":"on",
    })
    client.post("/logout")
    response = client.post("/login", data={"username":"joao", "password":"123456"}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"



def test_card_create_in_any_area_and_read_only_blocked(client):
    vitor_id = seed_test()
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        admin = db.scalar(select(User).where(User.username == "vh"))
        nana = Person(workspace_id=workspace_id, name="Nana", person_type=PersonType.personal)
        db.add(nana); db.flush()
        vitor_account = Account(workspace_id=workspace_id, person_id=vitor_id, name="Conta Vitor", account_type=AccountType.checking)
        nana_account = Account(workspace_id=workspace_id, person_id=nana.id, name="Conta Nana", account_type=AccountType.checking)
        db.add_all([vitor_account, nana_account]); db.flush()
        nana_user = User(system_account_id=admin.system_account_id, username="nana", full_name="Nana",
                         password_hash=hash_password("senha-nana-123"), account_role=AccountRole.member,
                         default_person_id=nana.id)
        db.add(nana_user); db.flush()
        db.add(WorkspaceMember(workspace_id=workspace_id, user_id=nana_user.id, role=MemberRole.editor))
        db.commit()
        nana_id, nana_user_id = nana.id, nana_user.id
        vitor_account_id, nana_account_id = vitor_account.id, nana_account.id
    client.post("/login", data={"username": "vh", "password": "123456"})
    card = {"name": "C6", "brand": "", "credit_limit": "1000", "closing_day": "5", "due_day": "12", "color": "#111111"}
    assert client.post("/cards", data={**card, "account_id": str(nana_account_id)}, follow_redirects=False).status_code == 303
    client.post(f"/account/users/{nana_user_id}/access", data={"area_access": [f"{nana_id}:write", f"{vitor_id}:read"]})
    client.post("/logout")
    client.post("/login", data={"username": "nana", "password": "senha-nana-123"})
    assert client.post("/cards", data={**card, "name": "Nana", "account_id": str(nana_account_id)}, follow_redirects=False).status_code == 303
    assert client.post("/cards", data={**card, "name": "X", "account_id": str(vitor_account_id)}, follow_redirects=False).status_code == 403
    with SessionLocal() as db:
        assert db.scalar(select(func.count(Card.id))) == 2


def test_account_can_be_edited_including_balance(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    client.post("/accounts", data={"name": "Conta", "bank_name": "Itau", "account_type": "checking",
        "person_id": str(area_id), "initial_balance": "10", "color": "#6c5ce7"})
    with SessionLocal() as db:
        account_id = db.scalar(select(Account.id))
    assert f"/accounts/{account_id}/edit" in client.get("/accounts").text
    response = client.post(f"/accounts/{account_id}/edit", data={"name": "Conta C6", "bank_name": "C6",
        "account_type": "savings", "person_id": str(area_id), "initial_balance": "1234.56", "color": "#000000"},
        follow_redirects=False)
    assert response.status_code == 303
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        assert account.id == account_id and account.name == "Conta C6" and account.bank_name == "C6"
        assert account.account_type == AccountType.savings and account.initial_balance == Decimal("1234.56")
    assert client.post("/accounts/999999/edit", data={"name": "x", "account_type": "checking",
        "person_id": str(area_id)}, follow_redirects=False).status_code == 404


def test_financing_edit_corrects_installments_without_payments(client):
    area_id = seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    client.post("/financings", data={"description": "Carro", "paid_installments": "5",
        "total_installments": "12", "installment_amount": "500", "person_id": str(area_id),
        "account_id": "", "category_id": "", "financed_amount": "", "outstanding_balance": "",
        "nominal_interest_rate": "", "institution": "", "due_day": "", "notes": ""})
    with SessionLocal() as db:
        financing = db.scalar(select(Financing)); financing_id, rule_id = financing.id, financing.recurrence_rule_id
    base = {"description": "Carro", "person_id": str(area_id), "institution": "", "account_id": "",
            "category_id": "", "financed_amount": "", "nominal_interest_rate": "", "due_day": "", "notes": ""}
    assert client.post(f"/financings/{financing_id}/edit", data={**base, "paid_installments": "9",
        "total_installments": "12"}, follow_redirects=False).status_code == 303
    with SessionLocal() as db:
        financing = db.get(Financing, financing_id); rule = db.get(RecurrenceRule, rule_id)
        assert financing.paid_installments == 9 and financing.total_installments == 12
        assert "10/12" in rule.description and rule.is_active and financing.status == "active"
        assert db.scalar(select(func.count(FinancingAmortization.id))) == 0
        assert db.scalar(select(func.count(Transaction.id))) == 0
    client.post(f"/financings/{financing_id}/edit", data={**base, "paid_installments": "13", "total_installments": "12"})
    with SessionLocal() as db:
        assert db.get(Financing, financing_id).paid_installments == 9
    client.post(f"/financings/{financing_id}/edit", data={**base, "paid_installments": "12", "total_installments": "12"})
    with SessionLocal() as db:
        assert db.get(Financing, financing_id).status == "paid" and not db.get(RecurrenceRule, rule_id).is_active


def test_month_view_defaults_to_still_open_month_and_honors_explicit_query(client):
    seed_test()
    client.post('/login', data={'username': 'vh', 'password': '123456'})
    today = date.today()
    previous_year, previous_month = ((today.year * 12 + today.month - 2) // 12, (today.year * 12 + today.month - 2) % 12 + 1)
    two_ago_year, two_ago_month = ((today.year * 12 + today.month - 3) // 12, (today.year * 12 + today.month - 3) % 12 + 1)
    with SessionLocal() as db:
        workspace_id = db.scalar(select(Workspace.id))
        db.add(AccountingPeriod(workspace_id=workspace_id, year=two_ago_year, month=two_ago_month, is_closed=True))
        db.commit()
        assert earliest_open_month(db, workspace_id, today) == (previous_year, previous_month)
    page = client.get('/month')
    assert page.status_code == 200
    assert f'<span class="macro-month">{previous_month:02d}</span>' in page.text
    explicit = client.get(f'/month?year={today.year}&month={today.month}')
    assert explicit.status_code == 200
    assert f'<span class="macro-month">{today.month:02d}</span>' in explicit.text


def test_dashboard_open_month_links_use_still_open_month(client):
    seed_test()
    client.post('/login', data={'username': 'vh', 'password': '123456'})
    page = client.get('/')
    assert page.status_code == 200
    assert page.text.count('href="/month">Abrir Visão mês') == 2
    assert f'/month?year={date.today().year}&month={date.today().month}' not in page.text


def test_month_year_switch_from_december_opens_january(client):
    seed_test()
    client.post("/login", data={"username": "vh", "password": "123456"})
    december = client.get("/month?year=2026&month=12")
    assert december.status_code == 200
    assert 'href="/month?year=2027&month=1"' in december.text
    assert 'href="/month?year=2027&month=12"' not in december.text
    # Previous year keeps the selected month.
    assert 'href="/month?year=2025&month=12"' in december.text
    november = client.get("/month?year=2026&month=11")
    assert november.status_code == 200
    assert 'href="/month?year=2027&month=11"' in november.text
