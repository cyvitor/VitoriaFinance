from datetime import date
from decimal import Decimal
import json
import logging

import pytest

from app.database import SessionLocal
from app.models import (
    Account, AccountRole, AccountType, Card, Category, MemberRole, Person, PersonType,
    SystemAccount, SystemSetting, Transaction, TransactionStatus, TransactionType, User,
    Workspace, WorkspaceMember,
)
from app.security import hash_password
from app.services.access_context import build_user_access_context
from app.services.financial_tools import ToolError, execute_tool
from app.services.telegram_agent import run_financial_agent


def setup_december_scenario(db):
    system = SystemAccount(name="Familia Busca")
    db.add(system); db.flush()
    user = User(
        system_account_id=system.id, username="busca-user", full_name="Vitor",
        password_hash=hash_password("password123"), account_role=AccountRole.admin,
    )
    workspace = Workspace(system_account_id=system.id, name="Casa Busca")
    db.add_all([user, workspace]); db.flush()
    db.add(WorkspaceMember(user_id=user.id, workspace_id=workspace.id, role=MemberRole.editor))
    vitor = Person(workspace_id=workspace.id, name="Vitor", person_type=PersonType.personal)
    db.add(vitor); db.flush()
    user.default_person_id = vitor.id
    nuvirtual_account = Account(
        workspace_id=workspace.id, person_id=vitor.id, name="NuVirtual Conta",
        bank_name="Nubank", account_type=AccountType.checking, initial_balance=0,
    )
    other_account = Account(
        workspace_id=workspace.id, person_id=vitor.id, name="C6 Conta",
        bank_name="C6", account_type=AccountType.checking, initial_balance=0,
    )
    db.add_all([nuvirtual_account, other_account]); db.flush()
    nuvirtual_card = Card(
        workspace_id=workspace.id, account_id=nuvirtual_account.id, name="NuVirtual",
        closing_day=5, due_day=10,
    )
    other_card = Card(
        workspace_id=workspace.id, account_id=other_account.id, name="C6",
        closing_day=5, due_day=10,
    )
    db.add_all([nuvirtual_card, other_card]); db.flush()
    trabalho = Category(
        workspace_id=workspace.id, parent_name="Trabalho", name="Software",
        kind=TransactionType.expense,
    )
    mercado = Category(
        workspace_id=workspace.id, parent_name="Alimentação", name="Mercado",
        kind=TransactionType.expense,
    )
    cafe = Category(
        workspace_id=workspace.id, parent_name="Alimentação", name="Café",
        kind=TransactionType.expense,
    )
    db.add_all([trabalho, mercado, cafe]); db.flush()

    specs = []
    for index in range(20):
        description = f"Despesa {index + 1}"
        notes = None
        if index == 9:
            description, notes = "Café Central", "Café especial"
        elif index == 14:
            description, notes = "Padaria", "Pão e café"
        specs.append({
            "date": date(2026, 12, 31 - index), "description": description, "notes": notes,
            "amount": Decimal("10.00"), "status": TransactionStatus.paid,
            "competence": (2026, 12), "card": other_card, "account": other_account,
            "category": mercado,
        })
    specs.append({
        "date": date(2026, 12, 10), "description": "DeepInfra", "notes": None,
        "amount": Decimal("31.80"), "status": TransactionStatus.pending,
        "competence": (2026, 12), "card": nuvirtual_card, "account": nuvirtual_account,
        "category": trabalho,
    })
    for index in range(25):
        day = 9 - (index // 4)
        specs.append({
            "date": date(2026, 12, day), "description": f"Mercado {index + 1}", "notes": None,
            "amount": Decimal("5.00"), "status": TransactionStatus.paid,
            "competence": (2026, 12), "card": other_card, "account": other_account,
            "category": mercado,
        })
    specs.append({
        "date": date(2026, 12, 2), "description": "DeepInfra", "notes": None,
        "amount": Decimal("31.21"), "status": TransactionStatus.paid,
        "competence": (2026, 11), "card": nuvirtual_card, "account": nuvirtual_account,
        "category": trabalho,
    })
    for index in range(3):
        specs.append({
            "date": date(2026, 12, 1), "description": f"Despesa final {index + 1}", "notes": None,
            "amount": Decimal("7.00"), "status": TransactionStatus.paid,
            "competence": (2026, 12), "card": other_card, "account": other_account,
            "category": mercado,
        })
    # Insercao invertida: com a mesma data, id desc preserva a ordem desejada de posicoes.
    for spec in reversed(specs):
        db.add(Transaction(
            workspace_id=workspace.id, person_id=vitor.id, transaction_type=TransactionType.expense,
            description=spec["description"], notes=spec["notes"], amount=spec["amount"],
            transaction_date=spec["date"], competence_year=spec["competence"][0],
            competence_month=spec["competence"][1], status=spec["status"],
            card_id=spec["card"].id, account_id=spec["account"].id,
            category_id=spec["category"].id, payment_method="Crédito",
            created_by_id=user.id,
        ))
    db.commit()
    db.refresh(user)
    return user, nuvirtual_card, other_card, nuvirtual_account, other_account


DECEMBER = {"start_date": "2026-12-01", "end_date": "2026-12-31"}


def query(db, user, **arguments):
    context = build_user_access_context(db, user)
    return execute_tool(db, context, "consultar_despesas", {**DECEMBER, **arguments})


@pytest.mark.parametrize("term", ["deep infra", "deepinfra", "deep-infra", "DeepInfra"])
def test_search_by_description_finds_both_deepinfra_beyond_position_20(term):
    with SessionLocal() as db:
        user, *_ = setup_december_scenario(db)
        result = query(db, user, search=term)
        assert result["count"] == 2
        assert result["total_count"] == 2
        assert result["items_returned"] == 2
        assert result["truncated"] is False
        assert result["total"] == "63.01"
        assert result["approximate_match"] is False
        assert {item["description"] for item in result["items"]} == {"DeepInfra"}
        pending = [item for item in result["items"] if item["status"] == "pending"]
        assert len(pending) == 1
        assert pending[0]["amount"] == "31.80"
        assert pending[0]["card"] == "NuVirtual"
        assert pending[0]["competence"] == "2026-12"
        paid = [item for item in result["items"] if item["status"] == "paid"]
        assert len(paid) == 1
        assert paid[0]["amount"] == "31.21"
        assert paid[0]["competence"] == "2026-11"


def test_search_accepts_typo_with_approximate_match_flag():
    with SessionLocal() as db:
        user, *_ = setup_december_scenario(db)
        result = query(db, user, search="deppinfra")
        assert result["count"] == 2
        assert result["total"] == "63.01"
        assert result["approximate_match"] is True
        assert all(item["approximate_match"] is True for item in result["items"])
        assert {item["amount"] for item in result["items"]} == {"31.80", "31.21"}


def test_structured_filters_card_account_and_status():
    with SessionLocal() as db:
        user, *_ = setup_december_scenario(db)
        by_card = query(db, user, card="NuVirtual")
        assert by_card["count"] == 2
        assert by_card["total"] == "63.01"
        assert by_card["card"] == "NuVirtual"

        by_account = query(db, user, account="nuvirtual conta")
        assert by_account["count"] == 2
        assert by_account["total"] == "63.01"

        pending = query(db, user, status="pending")
        assert pending["count"] == 1
        assert pending["total"] == "31.80"
        assert pending["items"][0]["description"] == "DeepInfra"

        paid = query(db, user, status="paid")
        assert paid["count"] == 49
        assert paid["total"] == "377.21"
        assert all(item["status"] == "paid" for item in paid["items"])

        with pytest.raises(ToolError):
            query(db, user, status="invalido")


def test_competence_is_optional_and_purchase_date_remains_default():
    with SessionLocal() as db:
        user, *_ = setup_december_scenario(db)
        default = query(db, user, search="deepinfra")
        assert default["count"] == 2
        assert default["total"] == "63.01"
        assert default["period_basis"] == "purchase"

        by_competence = query(db, user, search="deepinfra", competence="2026-12")
        assert by_competence["count"] == 1
        assert by_competence["total"] == "31.80"
        assert by_competence["items"][0]["status"] == "pending"

        by_basis = query(db, user, search="deepinfra", period_basis="competence")
        assert by_basis["count"] == 1
        assert by_basis["total"] == "31.80"
        assert by_basis["period_basis"] == "competence"

        december_default = query(db, user)
        assert december_default["count"] == 50
        assert december_default["total"] == "409.01"


def test_nonexistent_category_falls_back_to_description_search():
    with SessionLocal() as db:
        user, *_ = setup_december_scenario(db)
        result = query(db, user, category="DeepInfra")
        assert result["count"] == 2
        assert result["total"] == "63.01"
        assert result["search"] == "DeepInfra"
        assert result["category"] is None
        assert result["category_fallback"]["applied"] is True
        assert result["category_fallback"]["requested_category"] == "DeepInfra"
        assert "nao cadastrada" in result["category_fallback"]["message"].casefold()


def test_existing_category_without_transactions_stays_empty():
    with SessionLocal() as db:
        user, *_ = setup_december_scenario(db)
        cafe = query(db, user, category="Café")
        assert cafe["count"] == 0
        assert cafe["total"] == "0.00"
        assert cafe["category"] == "Café"
        assert cafe["search"] is None
        assert cafe["category_fallback"] is None
        assert "cadastrada" in (cafe["list_note"] or "").casefold()

        software = query(db, user, category="Software",
                         start_date="2026-11-01", end_date="2026-11-30")
        assert software["count"] == 0
        assert software["total"] == "0.00"
        assert software["category"] == "Software"
        assert software["category_fallback"] is None


def test_card_and_account_match_ignoring_spaces_and_hyphens():
    with SessionLocal() as db:
        user, *_ = setup_december_scenario(db)
        for term in ("nu virtual", "nu-virtual", "NuVirtual"):
            by_card = query(db, user, card=term)
            assert by_card["count"] == 2
            assert by_card["total"] == "63.01"
            assert by_card["card"] == "NuVirtual"
        for term in ("nu virtual conta", "nu-virtual-conta", "nuvirtual conta"):
            by_account = query(db, user, account=term)
            assert by_account["count"] == 2
            assert by_account["total"] == "63.01"
            assert by_account["account"] == "NuVirtual Conta"


def test_card_and_account_ambiguity_is_preserved_with_compact_matching():
    with SessionLocal() as db:
        user, nuvirtual_card, _other_card, nuvirtual_account, _other_account = setup_december_scenario(db)
        db.add(Card(
            workspace_id=nuvirtual_card.workspace_id, account_id=nuvirtual_account.id,
            name="Nu Virtual", closing_day=5, due_day=10,
        ))
        db.add(Account(
            workspace_id=nuvirtual_account.workspace_id, person_id=nuvirtual_account.person_id,
            name="Nu Virtual Conta", bank_name="Nubank",
            account_type=AccountType.checking, initial_balance=0,
        ))
        db.commit()
        with pytest.raises(ToolError, match="ambig"):
            query(db, user, card="nu virtual")
        with pytest.raises(ToolError, match="ambig"):
            query(db, user, account="nu virtual conta")


def test_truncation_is_explicit_and_search_returns_all_matches():
    with SessionLocal() as db:
        user, *_ = setup_december_scenario(db)
        full = query(db, user)
        assert full["count"] == 50
        assert full["total_count"] == 50
        assert full["items_returned"] == 20
        assert full["truncated"] is True
        assert full["has_more"] is True
        assert len(full["items"]) == 20
        assert "parcial" in full["list_note"].casefold()
        assert all(item["description"] != "DeepInfra" for item in full["items"])

        searched = query(db, user, search="mercado")
        assert searched["count"] == 25
        assert searched["total_count"] == 25
        assert searched["items_returned"] == 25
        assert searched["truncated"] is False
        assert len(searched["items"]) == 25

        page = query(db, user, search="mercado", limit=10, offset=20)
        assert page["total_count"] == 25
        assert page["items_returned"] == 5
        assert page["truncated"] is True
        assert page["has_more"] is False
        assert page["offset"] == 20
        assert len(page["items"]) == 5


def test_search_normalizes_accents_case_and_matches_notes():
    with SessionLocal() as db:
        user, *_ = setup_december_scenario(db)
        for term in ("cafe", "café", "CAFÉ"):
            result = query(db, user, search=term)
            assert result["count"] == 2
            assert result["total"] == "20.00"
            assert {item["description"] for item in result["items"]} == {"Café Central", "Padaria"}
            assert result["approximate_match"] is False
        notes = query(db, user, search="pao")
        assert notes["count"] == 1
        assert notes["items"][0]["description"] == "Padaria"
        assert notes["approximate_match"] is False


def test_tool_call_and_result_are_logged_at_info_without_sensitive_data(monkeypatch):
    responses = iter([
        json.dumps({"action": "tool", "tool": "consultar_despesas",
                    "arguments": {"start_date": "2026-12-01", "end_date": "2026-12-31",
                                  "search": "deepinfra", "password": "segredo-nao-logar"}}),
        "Encontrei dois lançamentos DeepInfra, totalizando R$ 63,01.",
    ])
    monkeypatch.setattr("app.services.telegram_agent._complete", lambda *args, **kwargs: next(responses))
    monkeypatch.setattr("app.services.telegram_agent._extract_memories", lambda *args: None)
    logger = logging.getLogger("vitoria.bot")
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Capture()
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        with SessionLocal() as db:
            user, *_ = setup_december_scenario(db)
            db.add_all([SystemSetting(key="deepinfra_api_key", value="secret", is_secret=True),
                        SystemSetting(key="deepinfra_model", value="deepseek")])
            db.commit()
            run_financial_agent(db, user, "quanto ja gastei com deepinfra esse mes?")
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
    call_records = [record for record in records if "tool_call" in record.getMessage()]
    result_records = [record for record in records if "tool_result" in record.getMessage()]
    assert call_records and "deepinfra" in call_records[0].getMessage()
    assert "segredo-nao-logar" not in call_records[0].getMessage()
    assert call_records[0].levelno == logging.INFO
    assert result_records and "count': 2" in result_records[0].getMessage()
    assert "truncated': False" in result_records[0].getMessage()
    assert result_records[0].levelno == logging.INFO
