"""Fluxo de categoria no gasto rapido: excecao pontual, opcoes e sem loop (T1-T14)."""
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.automation import telegram_bot
from app.database import SessionLocal
from app.models import (
    Account, AccountType, Card, Category, MonthlyBudget, Person, SystemSetting, TelegramExpenseDraft,
    Transaction, TransactionStatus, TransactionType, UserMemory, Workspace,
)
from app.services import bot_confirmations, telegram_agent
from app.services.access_context import build_user_access_context
from app.services.financial_tools import execute_tool
from app.services.telegram_agent import _pending_context, run_financial_agent
from app.services.telegram_expenses import (
    _infer_category, confirm_expense_draft, draft_category_options, resolve_category_answer,
)
from test_telegram_expenses import setup_linked_user

EXTRACTOR_SUGGESTION = [
    {"type": "category_preference", "subject": "hiperideal",
     "value": {"category": "Outros > Outros"},
     "summary": "Hiperideal e Outros > Outros.", "confidence": 0.9},
    {"type": "merchant_alias", "subject": "hiperideal",
     "value": {"merchant": "Hiperideal"},
     "summary": "Hiperideal e um estabelecimento.", "confidence": 0.8},
]


def _seed(db, variant="A"):
    user = setup_linked_user(db)
    person = db.get(Person, user.default_person_id)
    workspace_id = person.workspace_id
    categories = [
        Category(workspace_id=workspace_id, name="Padaria", parent_name="Alimentação",
                 kind=TransactionType.expense),
        Category(workspace_id=workspace_id, name="Cinema", parent_name="Lazer",
                 kind=TransactionType.expense),
        Category(workspace_id=workspace_id, name="Jogos", parent_name="Lazer",
                 kind=TransactionType.expense),
        Category(workspace_id=workspace_id, name="Medicamentos", parent_name="Saude",
                 kind=TransactionType.expense),
        Category(workspace_id=workspace_id, name="Beleza", parent_name="Cuidados Pessoais",
                 kind=TransactionType.expense),
        Category(workspace_id=workspace_id, name="Doações", parent_name="Outros",
                 kind=TransactionType.expense),
        Category(workspace_id=workspace_id, name="Impostos", parent_name="Outros",
                 kind=TransactionType.expense),
        Category(workspace_id=workspace_id, name="Emergências", parent_name="Outros",
                 kind=TransactionType.expense),
        Category(workspace_id=workspace_id, name="Reembolsos", parent_name="Outros",
                 kind=TransactionType.expense),
        Category(workspace_id=workspace_id, name="Outros", parent_name="Outros",
                 kind=TransactionType.expense),
    ]
    if variant == "B":
        categories.append(Category(workspace_id=workspace_id, name="Outros", parent_name="Lazer",
                                   kind=TransactionType.expense))
    if variant == "C":
        categories.append(Category(workspace_id=workspace_id, name="Outros", parent_name=None,
                                   kind=TransactionType.expense))
    db.add_all(categories)
    account = Account(workspace_id=workspace_id, person_id=person.id, name="Conta C6",
                      account_type=AccountType.checking)
    db.add(account)
    db.flush()
    card = Card(workspace_id=workspace_id, account_id=account.id, name="C6",
                closing_day=5, due_day=12)
    db.add(card)
    db.add_all([
        SystemSetting(key="deepinfra_api_key", value="secret", is_secret=True),
        SystemSetting(key="deepinfra_model", value="deepseek"),
    ])
    db.commit()
    return user, workspace_id, person, card


def _category(db, workspace_id, name, parent=None):
    query = select(Category).where(
        Category.workspace_id == workspace_id, Category.name == name,
        Category.kind == TransactionType.expense,
    )
    if parent is None:
        query = query.where(Category.parent_name.is_(None))
    else:
        query = query.where(Category.parent_name == parent)
    return db.scalar(query)


def _add_budget(db, user, person, category, amount):
    db.add(MonthlyBudget(
        workspace_id=person.workspace_id, person_id=person.id, category_id=category.id,
        amount=Decimal(amount), start_year=date.today().year, start_month=1,
        include_in_projection=True, created_by_id=user.id,
    ))
    db.commit()


class FakeModel:
    def __init__(self, decisions, extractor=None, synth="Resposta do modelo"):
        self.decisions = list(decisions)
        self.extractor = extractor
        self.synth = synth
        self.calls = []

    def __call__(self, token, model, messages, *args, **kwargs):
        system = messages[0]["content"] if messages else ""
        if kwargs.get("json_mode") and "extraia apenas" in system:
            self.calls.append("extractor")
            candidates = [] if self.extractor is None else self.extractor
            return json.dumps({"candidates": candidates})
        if kwargs.get("json_mode") and "Voce e Vitoria" in system:
            self.calls.append("selector")
            if not self.decisions:
                raise AssertionError("modelo chamado sem decisao preparada")
            item = self.decisions.pop(0)
            return item if isinstance(item, str) else json.dumps(item)
        self.calls.append("synthesis")
        return self.synth


def _install_model(monkeypatch, decisions, *, extractor=None, real_memories=False):
    fake = FakeModel(decisions, extractor=extractor)
    monkeypatch.setattr("app.services.telegram_agent._complete", fake)
    if not real_memories:
        monkeypatch.setattr("app.services.telegram_agent._extract_memories", lambda *args, **kwargs: None)
    return fake


def _spy_preference(monkeypatch):
    calls = []

    def fake_save(db, user, arguments):
        calls.append(arguments)
        return {"saved": True, "preference": "nao deveria salvar"}

    monkeypatch.setattr("app.services.telegram_agent._save_preference", fake_save)
    return calls


def _decision(tool, arguments):
    return {"action": "tool", "tool": tool, "arguments": arguments}


def _datas(reply):
    keyboard = getattr(reply, "keyboard", None) or []
    return [button["callback_data"] for row in keyboard for button in row]


@pytest.mark.parametrize("variant", ["A", "B", "C"])
def test_t1_resolve_category_answer_variants(monkeypatch, variant):
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db, variant)
        for text in ("outros", "Outros", "OUTROS", "Outros outros", "outros > outros",
                     "Outros > Outros", "outro"):
            answer = resolve_category_answer(db, workspace_id, text)
            assert answer["status"] == "resolved", (variant, text, answer)
            assert (answer["category"].parent_name, answer["category"].name) == (
                "Outros", "Outros"), (variant, text)
        for text in ("Outros > Emergencias", "emergencias"):
            answer = resolve_category_answer(db, workspace_id, text)
            assert answer["status"] == "resolved", (variant, text)
            assert (answer["category"].parent_name, answer["category"].name) == (
                "Outros", "Emergências")
        for text in ("alimentacao padaria", "padaria"):
            answer = resolve_category_answer(db, workspace_id, text)
            assert answer["status"] == "resolved", (variant, text)
            assert (answer["category"].parent_name, answer["category"].name) == (
                "Alimentação", "Padaria")
        pharmacy = resolve_category_answer(db, workspace_id, "farmacia")
        assert pharmacy["status"] == "resolved"
        assert (pharmacy["category"].parent_name, pharmacy["category"].name) == (
            "Saude", "Medicamentos")
        cinema = _category(db, workspace_id, "Cinema", "Lazer")
        jogos = _category(db, workspace_id, "Jogos", "Lazer")
        numbered = resolve_category_answer(db, workspace_id, "2", [cinema.id, jogos.id])
        assert numbered["status"] == "resolved" and numbered["category"].name == "Jogos"
        lazer = resolve_category_answer(db, workspace_id, "lazer")
        assert lazer["status"] == "ambiguous"
        assert lazer["candidates"] and all(item.startswith("Lazer > ") for item in lazer["candidates"])
        assert "Lazer" not in lazer["candidates"]
        assert resolve_category_answer(db, workspace_id, "xyz")["status"] == "none"


def test_t2_one_time_category_in_same_quick_expense_message(monkeypatch):
    preferences = _spy_preference(monkeypatch)
    fake = _install_model(monkeypatch, [_decision("preparar_despesa", {
        "amount": 129.98, "description": "Hiperideal", "category": "Outros",
        "category_one_time": True, "card": "C6", "payment_method": "credit",
    })], extractor=EXTRACTOR_SUGGESTION, real_memories=True)
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        _add_budget(db, user, person, _category(db, workspace_id, "Mercado", "Alimentacao"), "500.00")
        _add_budget(db, user, person, _category(db, workspace_id, "Outros", "Outros"), "300.00")
        reply = run_financial_agent(
            db, user, "129,98 hiperideal, só dessa vez coloca categoria outros",
        )
        draft = db.scalar(select(TelegramExpenseDraft).where(
            TelegramExpenseDraft.user_id == user.id,
            TelegramExpenseDraft.status == "awaiting_confirmation",
        ))
        assert draft is not None
        assert draft.one_time_category is True
        assert draft.category_source == "user"
        assert (draft.category.parent_name, draft.category.name) == ("Outros", "Outros")
        assert "Categoria: Outros > Outros" in reply
        assert "Mercado" not in reply
        assert "Categoria só para este gasto (não altera o que aprendi)." in reply
        assert "Orçamento de Outros > Outros" in reply
        assert "Qual categoria?" not in reply
        assert "Estou me referindo a esta despesa" not in reply
        assert db.scalars(select(UserMemory)).all() == []
        assert preferences == []


def test_t3_quick_expense_inferred_then_one_time_override_and_local_confirm(monkeypatch):
    preferences = _spy_preference(monkeypatch)
    fake = _install_model(monkeypatch, [
        _decision("preparar_despesa", {
            "amount": 129.98, "description": "Hiperideal", "card": "C6", "payment_method": "credit",
        }),
        _decision("atualizar_despesa", {"category": "outros", "category_one_time": True}),
    ])
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        first = run_financial_agent(db, user, "129,98 hiperideal")
        assert "Categoria: Alimentacao > Mercado" in first
        second = run_financial_agent(db, user, "Só dessa vez categoria outros")
        assert "Categoria: Outros > Outros" in second
        draft = db.scalar(select(TelegramExpenseDraft).where(
            TelegramExpenseDraft.user_id == user.id,
            TelegramExpenseDraft.status == "awaiting_confirmation",
        ))
        assert draft.one_time_category is True and draft.category_source == "user"
        calls_before = len(fake.calls)
        confirmed = run_financial_agent(db, user, "sim")
        assert len(fake.calls) == calls_before
        assert "registrada com sucesso" in confirmed
        transaction = db.scalar(select(Transaction))
        assert transaction.category_exception is True
        assert (transaction.category.parent_name, transaction.category.name) == ("Outros", "Outros")
        assert preferences == []


def test_t4_category_answer_resolves_in_same_reply_without_list(monkeypatch):
    preferences = _spy_preference(monkeypatch)
    variants = ("Outros", "Outros outros", "Outros > Outros")
    decisions = []
    for variant in variants:
        decisions.extend([
            _decision("preparar_despesa", {
                "amount": 47.90, "description": "Batom mãe", "card": "C6", "payment_method": "credit",
            }),
            _decision("atualizar_despesa", {"category": variant}),
        ])
    _install_model(monkeypatch, decisions)
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        for variant in variants:
            initial = run_financial_agent(db, user, "47,90 batom mãe")
            assert "Categoria: Sem categoria" in initial
            updated = run_financial_agent(db, user, variant)
            assert "Categoria: Outros > Outros" in updated
            assert "Qual categoria?" not in updated
            assert "Estou me referindo a esta despesa" not in updated
            assert "Categoria só para este gasto" not in updated
            execute_tool(db, build_user_access_context(db, user), "cancelar_despesa", {})
        assert preferences == []


@pytest.mark.parametrize("second_text", ["lazer", "lazar"])
def test_t5_no_loop_only_one_numbered_list_then_best_candidate(monkeypatch, second_text):
    _install_model(monkeypatch, [
        _decision("preparar_despesa", {
            "amount": 57, "description": "GameStation", "category": "Lazer",
            "card": "C6", "payment_method": "credit",
        }),
        _decision("atualizar_despesa", {"category": second_text}),
    ])
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        first = run_financial_agent(db, user, "gastei 57 no gamestation categoria lazer")
        assert "Qual categoria? Responda com o número ou o nome:" in first
        assert "1. Lazer > Cinema" in first and "2. Lazer > Jogos" in first
        assert "Estou me referindo a esta despesa" not in first
        keyboard = db.info.get("bot_keyboard") or []
        assert not any(str(button.get("callback_data", "")).startswith("ok:c:")
                       for row in keyboard for button in row)
        second = run_financial_agent(db, user, second_text)
        assert "Entendi como Lazer >" in second
        assert "Se não for essa, diga a categoria certa." in second
        assert "Categoria: Lazer >" in second
        assert "Qual categoria?" not in second
        assert (first + second).count("Qual categoria?") == 1
        draft = db.scalar(select(TelegramExpenseDraft).where(
            TelegramExpenseDraft.user_id == user.id,
            TelegramExpenseDraft.status == "awaiting_confirmation",
        ))
        assert draft.category_request is None and draft.category_attempts == 0
        assert draft.category.parent_name == "Lazer"


def test_t6_confirmation_lock_and_keyboards(monkeypatch):
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        context = build_user_access_context(db, user)
        pending = execute_tool(db, context, "preparar_despesa", {
            "amount": 30, "description": "GameStation", "category": "Lazer",
            "card": "C6", "payment_method": "credit",
        })
        assert pending["status"] == "missing_information"
        draft = db.scalar(select(TelegramExpenseDraft).where(
            TelegramExpenseDraft.user_id == user.id,
            TelegramExpenseDraft.status == "awaiting_confirmation",
        ))
        assert draft.category_request == "Lazer"
        blocked = execute_tool(db, context, "confirmar_despesa", {})
        assert blocked["status"] == "missing_information"
        assert blocked["category_options"]
        assert confirm_expense_draft(db, user) is None
        assert db.scalars(select(Transaction)).all() == []
        reply = bot_confirmations.handle_confirm(db, user, "c", "d", draft.id)
        assert "Qual categoria?" in reply.text
        datas = _datas(reply)
        assert datas and all(item.startswith("ok:x:") for item in datas)
        assert not any(item.startswith("ok:c:") for item in datas)
        assert db.scalars(select(Transaction)).all() == []
        pending_keyboard = bot_confirmations.keyboard_for_pending(db, user.id)
        pending_datas = [button["callback_data"] for row in pending_keyboard for button in row]
        assert pending_datas and not any(item.startswith("ok:c:") for item in pending_datas)

        execute_tool(db, context, "cancelar_despesa", {})
        monkeypatch.setattr("app.services.telegram_agent._extract_memories", lambda *a, **k: None)
        monkeypatch.setattr("app.services.telegram_agent._complete",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("nao deveria chamar LLM")))
        prepared = execute_tool(db, context, "preparar_despesa", {
            "amount": 47.90, "description": "Batom mãe",
        })
        assert "Categoria: Sem categoria" in prepared["summary"]
        reply_confirm = run_financial_agent(db, user, "sim")
        assert "registrada com sucesso" in reply_confirm
        transaction = db.scalar(select(Transaction))
        assert transaction.category_id is None and transaction.category_exception is False


def test_t7_repeated_prepare_keeps_user_category_and_one_time(monkeypatch):
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        context = build_user_access_context(db, user)
        first = execute_tool(db, context, "preparar_despesa", {
            "amount": 129.98, "description": "Hiperideal", "category": "Outros",
            "category_one_time": True, "card": "C6", "payment_method": "credit",
        })
        assert "Categoria: Outros > Outros" in first["summary"]
        again = execute_tool(db, context, "preparar_despesa", {
            "amount": 129.98, "description": "Hiperideal",
        })
        assert "Categoria: Outros > Outros" in again["summary"]
        assert "Mercado" not in again["summary"]
        draft = db.scalar(select(TelegramExpenseDraft).where(
            TelegramExpenseDraft.user_id == user.id,
            TelegramExpenseDraft.status == "awaiting_confirmation",
        ))
        assert draft.category_source == "user" and draft.one_time_category is True
        assert (draft.category.parent_name, draft.category.name) == ("Outros", "Outros")


def test_t8_quick_expense_regression_exact_reply_and_no_llm_on_confirm(monkeypatch):
    fake = _install_model(monkeypatch, [_decision("preparar_despesa", {
        "amount": 56.85, "description": "Doce Pão", "card": "C6", "payment_method": "credit",
    })])
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        padaria = _category(db, workspace_id, "Padaria", "Alimentação")
        _add_budget(db, user, person, padaria, "200.00")
        db.add(UserMemory(
            user_id=user.id, memory_type="category_preference", subject="doce pao",
            value_json=json.dumps({"category": "Alimentação > Padaria"}),
            summary="Doce Pão é Alimentação > Padaria.", confidence=Decimal("0.950"),
        ))
        db.commit()
        reply = run_financial_agent(db, user, "56,85 doce pão")
        expected = (
            "Confirme este gasto:\n\n"
            "Descricao: Doce Pão\n"
            "Valor: R$ 56,85\n"
            f"Data: {date.today().strftime('%d/%m/%Y')}\n"
            "Area: Vitor\n"
            "Categoria: Alimentação > Padaria\n"
            "Forma de pagamento: Crédito\n"
            "Cartao: C6\n\n"
            "Orçamento de Alimentação > Padaria: havia R$ 200,00 disponíveis "
            "e restarão R$ 143,15 após esta compra.\n\n"
            "Posso registrar?"
        )
        assert reply == expected
        assert fake.calls == ["selector", "synthesis"]
        keyboard = db.info.get("bot_keyboard")
        draft = db.scalar(select(TelegramExpenseDraft).where(
            TelegramExpenseDraft.user_id == user.id,
            TelegramExpenseDraft.status == "awaiting_confirmation",
        ))
        assert keyboard == [[
            {"text": "✅ Confirmar", "callback_data": f"ok:c:d:{draft.id}"},
            {"text": "❌ Cancelar", "callback_data": f"ok:x:d:{draft.id}"},
        ]]
        confirmed = run_financial_agent(db, user, "sim")
        assert fake.calls == ["selector", "synthesis"]
        assert "registrada com sucesso" in confirmed
        transaction = db.scalar(select(Transaction))
        assert transaction.category.name == "Padaria"


def test_t9_learning_untouched_by_one_time_exception(monkeypatch):
    fake = _install_model(monkeypatch, [_decision("preparar_despesa", {
        "amount": 129.98, "description": "Hiperideal", "category": "Outros",
        "category_one_time": True, "card": "C6", "payment_method": "credit",
    })], extractor=EXTRACTOR_SUGGESTION, real_memories=True)
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        mercado = _category(db, workspace_id, "Mercado", "Alimentacao")
        for index in range(3):
            db.add(Transaction(
                workspace_id=workspace_id, person_id=person.id, transaction_type=TransactionType.expense,
                description="Hiperideal", amount=Decimal("80.00"),
                transaction_date=date(2026, 11, 1 + index),
                competence_year=2026, competence_month=11, category_id=mercado.id,
                created_by_id=user.id, source="web",
            ))
        db.add(UserMemory(
            user_id=user.id, memory_type="category_preference", subject="hiperideal",
            value_json=json.dumps({"category": "Alimentacao > Mercado"}),
            summary="Hiperideal é Alimentacao > Mercado.", confidence=Decimal("0.950"),
        ))
        db.commit()

        def snapshot():
            return [
                (item.memory_type, item.subject, item.summary, item.value_json,
                 str(item.confidence), item.is_active, item.observation_count, item.confirmation_count)
                for item in db.scalars(select(UserMemory).order_by(UserMemory.id)).all()
            ]

        before = snapshot()
        run_financial_agent(db, user, "129,98 hiperideal, só dessa vez coloca categoria outros")
        run_financial_agent(db, user, "sim")
        exception_tx = db.scalar(select(Transaction).where(Transaction.category_exception.is_(True)))
        assert exception_tx is not None
        assert (exception_tx.category.parent_name, exception_tx.category.name) == ("Outros", "Outros")
        assert snapshot() == before
        inferred, source = _infer_category(db, workspace_id, person.id, "Hiperideal", user.id)
        assert inferred.id == mercado.id and source == "historico do estabelecimento"

        db.query(UserMemory).delete()
        normal = db.scalars(select(Transaction).where(
            Transaction.category_exception.is_(False),
            Transaction.description == "Hiperideal",
        ).order_by(Transaction.id)).all()
        for item in normal[1:]:
            db.delete(item)
        db.commit()
        inferred_one, source_one = _infer_category(db, workspace_id, person.id, "Hiperideal", user.id)
        assert inferred_one.id == mercado.id and source_one == "historico do estabelecimento"


def test_t10_normal_correction_keeps_learning(monkeypatch):
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        context = build_user_access_context(db, user)
        execute_tool(db, context, "preparar_despesa", {
            "amount": 89, "description": "Batom", "card": "C6", "payment_method": "credit",
        })
        updated = execute_tool(db, context, "atualizar_despesa", {
            "category": "Cuidados Pessoais > Beleza",
        })
        assert updated["status"] == "awaiting_confirmation"
        assert "Categoria: Cuidados Pessoais > Beleza" in updated["summary"]
        assert "Categoria só para este gasto" not in updated["summary"]
        draft = db.scalar(select(TelegramExpenseDraft).where(
            TelegramExpenseDraft.user_id == user.id,
            TelegramExpenseDraft.status == "awaiting_confirmation",
        ))
        assert draft.one_time_category is False and draft.category_source == "user"
        execute_tool(db, context, "confirmar_despesa", {})
        transaction = db.scalar(select(Transaction))
        assert transaction.category_exception is False
        assert (transaction.category.parent_name, transaction.category.name) == (
            "Cuidados Pessoais", "Beleza")
        inferred, source = _infer_category(db, workspace_id, person.id, "Batom", user.id)
        assert (inferred.parent_name, inferred.name) == ("Cuidados Pessoais", "Beleza")
        assert source == "historico do estabelecimento"


@pytest.mark.parametrize("status", ["awaiting_confirmation", "confirmed"])
def test_t11_recent_one_time_draft_blocks_only_category_and_merchant_memories(monkeypatch, status):
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        now = datetime.utcnow()
        db.add(TelegramExpenseDraft(
            user_id=user.id, workspace_id=workspace_id, person_id=person.id,
            description="Hiperideal", amount=Decimal("10.00"), transaction_date=date.today(),
            status=status, expires_at=now + timedelta(minutes=30),
            one_time_category=True, created_at=now,
            resolved_at=now if status == "confirmed" else None,
        ))
        db.commit()
        candidates = [
            {"type": "category_preference", "subject": "hiperideal",
             "value": {"category": "Outros > Outros"},
             "summary": "Hiperideal e Outros > Outros.", "confidence": 0.9},
            {"type": "merchant_alias", "subject": "padaria", "value": {"merchant": "Doce Pao"},
             "summary": "Padaria e Doce Pao.", "confidence": 0.8},
            {"type": "preferred_card", "subject": "cartao padrao", "value": {"card": "C6"},
             "summary": "Cartao padrao C6.", "confidence": 0.9},
            {"type": "user_preference", "subject": "data padrao", "value": {"date": "hoje"},
             "summary": "Data padrao hoje.", "confidence": 0.9},
        ]
        monkeypatch.setattr(
            "app.services.telegram_agent._complete",
            lambda *args, **kwargs: json.dumps({"candidates": candidates}),
        )
        telegram_agent._extract_memories(db, user, "token", "model")
        db.commit()
        stored = db.scalars(select(UserMemory).where(UserMemory.user_id == user.id)).all()
        assert {item.memory_type for item in stored} == {"preferred_card", "user_preference"}


def test_t12_number_shortcut_without_llm_and_out_of_range_goes_to_model(monkeypatch):
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        context = build_user_access_context(db, user)
        execute_tool(db, context, "preparar_despesa", {
            "amount": 57, "description": "GameStation", "category": "Lazer",
            "card": "C6", "payment_method": "credit",
        })
        draft = db.scalar(select(TelegramExpenseDraft).where(
            TelegramExpenseDraft.user_id == user.id,
            TelegramExpenseDraft.status == "awaiting_confirmation",
        ))
        options = [category.id for category in draft_category_options(db, draft)]
        assert len(options) >= 2
        second_category = db.get(Category, options[1])
        monkeypatch.setattr("app.services.telegram_agent._extract_memories", lambda *a, **k: None)
        monkeypatch.setattr("app.services.telegram_agent._complete",
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError("nao deveria chamar LLM")))
        reply = run_financial_agent(db, user, "2")
        assert f"Categoria: {second_category.parent_name} > {second_category.name}" in reply
        db.refresh(draft)
        assert draft.category_id == second_category.id and draft.category_request is None

        execute_tool(db, context, "cancelar_despesa", {})
        execute_tool(db, context, "preparar_despesa", {
            "amount": 57, "description": "GameStation", "category": "Lazer",
            "card": "C6", "payment_method": "credit",
        })
        fake = _install_model(monkeypatch, [
            _decision("atualizar_despesa", {"category_option": 9}),
        ])
        reply_nine = run_financial_agent(db, user, "9")
        assert "selector" in fake.calls
        current = db.scalar(select(TelegramExpenseDraft).where(
            TelegramExpenseDraft.user_id == user.id,
            TelegramExpenseDraft.status == "awaiting_confirmation",
        ))
        assert current.one_time_category is False
        assert current.category_request is None
        assert "Qual categoria?" not in reply_nine
        assert db.scalars(select(Transaction)).all() == []


def test_t13_pending_context_includes_current_requested_options_and_one_time(monkeypatch):
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        context = build_user_access_context(db, user)
        execute_tool(db, context, "preparar_despesa", {
            "amount": 30, "description": "GameStation", "category": "Mercado",
            "card": "C6", "payment_method": "credit",
        })
        execute_tool(db, context, "atualizar_despesa", {
            "category": "Lazer", "category_one_time": True,
        })
        pending = _pending_context(db, user)
        assert "Categoria atual: Alimentacao > Mercado" in pending
        assert "Categoria pedida: Lazer" in pending
        assert "opcoes_de_categoria:" in pending
        assert "1. Lazer > Cinema" in pending
        assert "2. Lazer > Jogos" in pending
        assert "one_time_category: true" in pending


def test_t14_no_forbidden_literal_in_app_and_preference_never_saved(monkeypatch):
    app_dir = Path(__file__).resolve().parents[1] / "app"
    for path in app_dir.rglob("*.py"):
        assert "dessa vez" not in path.read_text(encoding="utf-8").casefold(), path
    preferences = _spy_preference(monkeypatch)
    _install_model(monkeypatch, [_decision("preparar_despesa", {
        "amount": 129.98, "description": "Hiperideal", "category": "Outros",
        "category_one_time": True, "card": "C6", "payment_method": "credit",
    })])
    with SessionLocal() as db:
        user, workspace_id, person, card = _seed(db)
        run_financial_agent(db, user, "129,98 hiperideal, só dessa vez coloca categoria outros")
        assert preferences == []
