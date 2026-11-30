"""DeepInfra fora/voltando (mock): ordem do chat, mensagem gravada antes da IA, fila e retomada natural."""
from datetime import date, datetime, timedelta
from decimal import Decimal
import json

import httpx
import pytest
from sqlalchemy import func, select

from app.automation import runner
from app.automation.telegram_bot import handle_message
from app.database import SessionLocal
from app.models import (AIPendingRequest, Person, SystemSetting, TelegramConversationMessage, Transaction,
                        TransactionType, User)
from app.services import ai_queue, llm_client
from app.services.llm_client import LLMConfig, LLMUnavailable, chat_completion
from test_telegram_expenses import message, setup_linked_user

URL = llm_client.DEEPINFRA_CHAT_URL


@pytest.fixture(autouse=True)
def circuito_limpo(monkeypatch):
    ai_queue.circuit.reset()
    monkeypatch.setattr(llm_client, "_sleep", lambda s: None)
    monkeypatch.setattr("app.services.telegram_agent._extract_memories", lambda *a, **k: None)
    yield
    ai_queue.circuit.reset()


class DeepInfra:
    """Mock HTTP da DeepInfra: ``up`` controla se aceita conexao; grava os prompts recebidos."""

    def __init__(self, up=False, reply="Oi! Estou aqui."):
        self.up, self.reply, self.posts, self.probes, self.timeouts = up, reply, [], 0, []
        self.media_calls = []

    transcript = "gastei 30 reais no mercado"
    vision = "Mercado Bom, R$ 54,90, hoje, cartao"

    def post(self, url, headers=None, json=None, timeout=None, files=None, data=None):
        self.timeouts.append(timeout)
        if not self.up:
            raise httpx.ConnectError("sem rota", request=httpx.Request("POST", url))
        if "/inference/" in url:  # Whisper
            self.media_calls.append("audio")
            return httpx.Response(200, json={"text": self.transcript}, request=httpx.Request("POST", url))
        if isinstance(json["messages"][0].get("content"), list):  # leitura de imagem
            self.media_calls.append("image")
            return httpx.Response(200, json={"choices": [{"message": {"content": self.vision}}]},
                                  request=httpx.Request("POST", url))
        self.posts.append(json["messages"])
        content = self.reply(json["messages"]) if callable(self.reply) else self.reply
        body = content if isinstance(content, str) and content.startswith("{") else \
            globals()["json"].dumps({"action": "respond", "reply": content})
        return httpx.Response(200, json={"choices": [{"message": {"content": body}}]},
                              request=httpx.Request("POST", url))

    def get(self, url, headers=None, timeout=None, **kwargs):
        self.probes += 1
        if not self.up:
            raise httpx.ConnectTimeout("sem rota", request=httpx.Request("GET", url))
        return httpx.Response(200, json={"data": []}, request=httpx.Request("GET", url))


@pytest.fixture
def deepinfra(monkeypatch):
    fake = DeepInfra()
    monkeypatch.setattr(llm_client.httpx, "post", fake.post)
    monkeypatch.setattr(ai_queue.httpx, "get", fake.get)
    return fake


def linked_user(db):
    user = setup_linked_user(db)
    db.add_all([SystemSetting(key="deepinfra_api_key", value="secret", is_secret=True),
                SystemSetting(key="deepinfra_model", value="deepseek")])
    db.commit()
    return user


def rows(db):
    return db.scalars(select(TelegramConversationMessage).order_by(TelegramConversationMessage.id)).all()


class Delivered(list):
    def __call__(self, user, channel, reply):
        self.append((user.id, channel, reply if isinstance(reply, str) else reply.text))


# ---------- timeout curto e falha transitoria ----------

def test_connect_failure_gives_up_fast_with_short_connect_timeout(deepinfra):
    config = LLMConfig(token="t", models=["a", "b"], attempts=3)
    with pytest.raises(LLMUnavailable) as caught:
        chat_completion(config, [{"role": "user", "content": "oi"}])
    assert caught.value.transient is True
    assert len(deepinfra.timeouts) == llm_client.MAX_CONNECT_FAILURES  # nao percorre 3 tentativas x 2 modelos
    assert deepinfra.timeouts[0].connect == llm_client.CONNECT_TIMEOUT_S
    assert deepinfra.timeouts[0].read == config.timeout_ms / 1000


def test_auth_error_is_not_transient(monkeypatch):
    def unauthorized(url, headers=None, json=None, timeout=None):
        return httpx.Response(401, json={}, request=httpx.Request("POST", url))
    monkeypatch.setattr(llm_client.httpx, "post", unauthorized)
    with pytest.raises(LLMUnavailable) as caught:
        chat_completion(LLMConfig(token="t", models=["a"]), [{"role": "user", "content": "oi"}])
    assert caught.value.transient is False


# ---------- ordem e gravacao antes da IA ----------

def test_user_message_is_saved_before_the_ai_and_before_the_reply(deepinfra):
    deepinfra.up = True
    seen = {}

    def reply(messages):
        with SessionLocal() as other:  # outra conexao: a mensagem ja foi commitada antes da chamada
            seen["saved"] = [(r.role, r.content, r.status) for r in rows(other)]
        return "Tudo certo por aqui!"
    deepinfra.reply = reply
    with SessionLocal() as db:
        linked_user(db)
        assert handle_message(db, message("ta ai?")) == "Tudo certo por aqui!"
        history = rows(db)
    assert seen["saved"] == [("user", "ta ai?", "processing")]
    assert [(r.role, r.status) for r in history] == [("user", "done"), ("assistant", "done")]
    assert history[0].id < history[1].id and history[0].created_at <= history[1].created_at


# ---------- DeepInfra fora: aviso natural e fila ----------

def test_outage_queues_message_and_answers_quickly_and_naturally(deepinfra):
    with SessionLocal() as db:
        linked_user(db)
        first = handle_message(db, message("gastei 50 no mercado"))
        calls_after_first = len(deepinfra.timeouts)
        second = handle_message(db, message("ta ai?"))
        assert first == ai_queue.QUEUED_FIRST and "sem acesso" in first and "assim que o servi" in first
        assert second == ai_queue.QUEUED_MORE
        assert len(deepinfra.timeouts) == calls_after_first  # circuito aberto: nem tenta, responde na hora
        history = rows(db)
        assert [(r.role, r.status) for r in history] == [
            ("user", "pending_ai"), ("assistant", "notice"), ("user", "pending_ai"), ("assistant", "notice")]
        pending = db.scalars(select(AIPendingRequest).order_by(AIPendingRequest.id)).all()
        assert [p.status for p in pending] == ["pending", "pending"]
        assert [p.prompt for p in pending] == ["gastei 50 no mercado", "ta ai?"]
        assert db.scalar(select(func.count(Transaction.id))) == 0
    assert ai_queue.is_down()


def test_queue_waits_for_backoff_and_keeps_pending_while_still_down(deepinfra):
    with SessionLocal() as db:
        linked_user(db)
        handle_message(db, message("oi"))
    delivered = Delivered()
    assert ai_queue.process_pending(SessionLocal, delivered) == 0 and deepinfra.probes == 0  # espera 1 min
    assert ai_queue.process_pending(SessionLocal, delivered, force=True) == 0 and deepinfra.probes == 1
    assert ai_queue.circuit.interval == ai_queue.PROBE_MAX_INTERVAL_S  # 60s -> 120s
    with SessionLocal() as db:
        assert db.scalar(select(AIPendingRequest.status)) == "pending"
    assert delivered == []


# ---------- DeepInfra voltou: retomada em ordem e natural ----------

def test_resume_processes_in_order_and_says_it_is_back(deepinfra):
    with SessionLocal() as db:
        user_id = linked_user(db).id
        handle_message(db, message("ta ai?"))
        handle_message(db, message("quanto gastei hoje?"))
    deepinfra.up = True
    deepinfra.reply = lambda messages: "resposta para: " + messages[-1]["content"]
    delivered = Delivered()
    assert ai_queue.process_pending(SessionLocal, delivered, force=True) == 2
    # a primeira resposta sempre avisa que voltou (o backend completa se o modelo esquecer); a segunda nao repete
    assert [d[2] for d in delivered] == ["Voltei, j\u00e1 estou funcionando de novo! resposta para: ta ai?",
                                         "resposta para: quanto gastei hoje?"]
    first_system, second_system = deepinfra.posts[0][0]["content"], deepinfra.posts[1][0]["content"]
    assert "RETOMADA APOS QUEDA DA IA" in first_system and "Voce acabou de voltar" in first_system
    assert "nao repita isso" in second_system  # so a primeira diz que voltou
    with SessionLocal() as db:
        history = rows(db)
        assert [(r.role, r.status) for r in history] == [
            ("user", "done"), ("assistant", "notice"), ("user", "done"), ("assistant", "notice"),
            ("assistant", "done"), ("assistant", "done")]
        assert {p.status for p in db.scalars(select(AIPendingRequest))} == {"done"}
        # o modelo enxerga a conversa na ordem certa, sem os avisos de sistema
        from app.services.chat_history import model_window
        assert [r.content for r in model_window(db, user_id)] == [
            "ta ai?", "quanto gastei hoje?", "Voltei, j\u00e1 estou funcionando de novo! resposta para: ta ai?",
            "resposta para: quanto gastei hoje?"]
    assert not ai_queue.is_down()
    assert ai_queue.process_pending(SessionLocal, delivered, force=True) == 0  # nada duplicado


def test_resume_tells_the_model_what_was_already_done_on_the_web(deepinfra):
    with SessionLocal() as db:
        user = linked_user(db)
        handle_message(db, message("gastei 42,50 na padaria"))
        person = db.get(Person, user.default_person_id)
        db.add(Transaction(workspace_id=person.workspace_id, transaction_type=TransactionType.expense,
                           description="Padaria Pao Quente", amount=Decimal("42.50"), transaction_date=date.today(),
                           person_id=person.id, created_by_id=user.id, source="web"))
        db.commit()
    deepinfra.up = True
    deepinfra.reply = "Voltei! Verifiquei e a padaria de R$ 42,50 ja esta lancada, entao nao fiz de novo."
    delivered = Delivered()
    ai_queue.process_pending(SessionLocal, delivered, force=True)
    system = deepinfra.posts[0][0]["content"]
    assert "Padaria Pao Quente" in system and "origem web" in system and "nao repita a acao" in system
    assert delivered[0][2].startswith("Voltei!")
    with SessionLocal() as db:
        assert db.scalar(select(func.count(Transaction.id))) == 1  # nada duplicado


def test_old_pending_message_asks_for_confirmation_instead_of_executing(deepinfra):
    with SessionLocal() as db:
        linked_user(db)
        handle_message(db, message("paga a luz de 180"))
        item = db.scalar(select(AIPendingRequest))
        item.created_at = datetime.utcnow() - timedelta(hours=30)
        db.commit()
    deepinfra.up = True
    delivered = Delivered()
    assert ai_queue.process_pending(SessionLocal, delivered, force=True) == 1
    assert deepinfra.posts == []  # nao executou
    assert "paga a luz de 180" in delivered[0][2] and "confirma" in delivered[0][2]
    with SessionLocal() as db:
        assert db.scalar(select(AIPendingRequest.status)) == "expired"


def test_resume_that_fails_again_stays_in_queue(deepinfra, monkeypatch):
    with SessionLocal() as db:
        linked_user(db)
        handle_message(db, message("oi"))
    deepinfra.up = True
    monkeypatch.setattr(llm_client.httpx, "post", DeepInfra(up=False).post)  # modelo de novo fora
    delivered = Delivered()
    assert ai_queue.process_pending(SessionLocal, delivered, force=True) == 0
    with SessionLocal() as db:
        item = db.scalar(select(AIPendingRequest))
        assert item.status == "pending" and item.attempts == 1
        assert rows(db)[0].status == "pending_ai"
    assert ai_queue.is_down() and delivered == []


def test_runner_delivers_resumed_reply_on_telegram(deepinfra):
    class Client:
        def __init__(self):
            self.sent = []

        def send_reply(self, chat_id, reply):
            self.sent.append((chat_id, reply if isinstance(reply, str) else reply.text))

    with SessionLocal() as db:
        linked_user(db)
        handle_message(db, message("ta ai?"))
    deepinfra.up = True
    deepinfra.reply = "Voltei! Estou funcionando de novo."
    client = Client()
    ai_queue.circuit.next_probe_at = 0  # passou o tempo de espera
    assert runner.resume_pending(client) == 1
    assert client.sent == [("777", "Voltei! Estou funcionando de novo.")]


# ---------- midia: audio, foto e PDF ----------

from app.models import ChatMedia  # noqa: E402
from app.services import telegram_media  # noqa: E402
from test_telegram_media import FakeTelegram, photo_message, voice_message  # noqa: E402


@pytest.fixture
def media_env(monkeypatch, tmp_path, deepinfra):
    monkeypatch.setenv("CHAT_MEDIA_STORAGE_DIR", str(tmp_path))
    with SessionLocal() as db:
        linked_user(db)
        db.add_all([SystemSetting(key="audio_transcription_model", value="openai/whisper-large-v3-turbo"),
                    SystemSetting(key="image_recognition_model", value="meta/vision-model")])
        db.commit()
    return deepinfra


def pdf_message():
    return {"document": {"file_id": "D1", "mime_type": "application/pdf", "file_name": "nota.pdf", "file_size": 2000},
            "caption": "almoco", "from": {"id": 777}, "chat": {"id": 777, "type": "private"}}


@pytest.mark.parametrize("kind", ["audio", "image", "pdf"])
def test_media_with_ai_down_is_stored_queued_and_resumed_naturally(media_env, monkeypatch, tmp_path, kind):
    deepinfra = media_env
    if kind == "pdf":
        monkeypatch.setattr("app.services.statement_balance.extract_pdf",
                            lambda data: ("", [(b"\xff\xd8jpeg", "image/jpeg")]))
    payload = {"audio": voice_message(), "image": photo_message("almoco"), "pdf": pdf_message()}[kind]
    data = {"audio": b"OggS" + b"x" * 3000, "image": b"\xff\xd8foto", "pdf": b"%PDF-1.4 fake"}[kind]
    with SessionLocal() as db:
        reply = handle_message(db, payload, media_client=FakeTelegram(data=data))
        assert reply == ai_queue.QUEUED_FIRST  # aviso natural na hora, sem esperar a IA
        request = db.scalar(select(AIPendingRequest))
        assert request.kind == kind and request.status == "pending" and request.media_key
        media = db.scalar(select(ChatMedia))
        assert media.message_id == request.message_id and media.storage_key == request.media_key
        assert (tmp_path / request.media_key).read_bytes() == data  # copia local para reprocessar
        assert [(r.role, r.status) for r in rows(db)] == [("user", "pending_ai"), ("assistant", "notice")]
    assert ai_queue.is_down()

    deepinfra.up = True
    tool = json.dumps({"action": "tool", "tool": "preparar_despesa",
                       "arguments": {"amount": 54.90, "description": "Mercado Bom"}})
    deepinfra.reply = (lambda messages: tool if "comprovante" in messages[-1]["content"]
                       else "Voltei! Vi o seu pedido e preparei o lancamento.")
    client_sent = []
    delivered = lambda user, channel, reply: client_sent.append(reply if isinstance(reply, str) else reply.text)
    assert ai_queue.process_pending(SessionLocal, delivered, force=True) == 1
    assert deepinfra.media_calls == (["audio"] if kind == "audio" else ["image"])  # reprocessou o arquivo
    assert "Voltei" in client_sent[0]
    if kind == "audio":
        assert "Entendi" in client_sent[0] and deepinfra.transcript[:10] in client_sent[0]
    assert "RETOMADA APOS QUEDA DA IA" in deepinfra.posts[0][0]["content"]
    with SessionLocal() as db:
        history = rows(db)
        assert [(r.role, r.status) for r in history] == [
            ("user", "done"), ("assistant", "notice"), ("assistant", "done")]
        assert history[0].id < history[2].id
        expected = {"audio": deepinfra.transcript, "image": "Mercado Bom", "pdf": "Mercado Bom"}[kind]
        assert expected in history[0].content and expected in db.scalar(select(ChatMedia)).transcript
        assert db.scalar(select(AIPendingRequest.status)) == "done"
        assert db.scalar(select(func.count(ChatMedia.id))) == 1  # nada duplicado
    assert ai_queue.process_pending(SessionLocal, delivered, force=True) == 0


def test_media_failing_again_on_resume_stays_queued(media_env):
    deepinfra = media_env
    with SessionLocal() as db:
        handle_message(db, photo_message(), media_client=FakeTelegram(data=b"\xff\xd8foto"))
    deepinfra.up = True
    original = deepinfra.post

    def vision_down(url, **kwargs):
        if isinstance((kwargs.get("json") or {}).get("messages", [{}])[0].get("content"), list):
            raise httpx.ReadTimeout("lento", request=httpx.Request("POST", url))
        return original(url, **kwargs)
    import app.services.chat_media as chat_media
    chat_media.httpx.post = vision_down
    try:
        assert ai_queue.process_pending(SessionLocal, lambda *a: None, force=True) == 0
    finally:
        chat_media.httpx.post = original
    with SessionLocal() as db:
        item = db.scalar(select(AIPendingRequest))
        assert item.status == "pending" and item.attempts == 1 and rows(db)[0].status == "pending_ai"
    assert ai_queue.is_down()


def test_old_media_asks_for_confirmation_instead_of_reprocessing(media_env):
    deepinfra = media_env
    with SessionLocal() as db:
        handle_message(db, voice_message(), media_client=FakeTelegram())
        item = db.scalar(select(AIPendingRequest))
        item.created_at = datetime.utcnow() - timedelta(hours=26)
        db.commit()
    deepinfra.up = True
    sent = []
    ai_queue.process_pending(SessionLocal, lambda u, c, r: sent.append(r), force=True)
    assert deepinfra.media_calls == [] and "confirma" in sent[0]


def test_agent_down_after_successful_transcription_queues_the_text(media_env, monkeypatch):
    deepinfra = media_env
    deepinfra.up = True
    real_post = deepinfra.post

    def agent_down(url, **kwargs):
        if "/inference/" in url:
            return real_post(url, **kwargs)
        raise httpx.ConnectError("sem rota", request=httpx.Request("POST", url))
    monkeypatch.setattr(llm_client.httpx, "post", agent_down)
    with SessionLocal() as db:
        reply = handle_message(db, voice_message(), media_client=FakeTelegram())
        text = reply if isinstance(reply, str) else reply.text
        assert "Entendi" in text and ai_queue.QUEUED_FIRST in text
        request = db.scalar(select(AIPendingRequest))
        assert request.kind == "text" and request.prompt == deepinfra.transcript
        assert db.scalar(select(ChatMedia.message_id)) == request.message_id  # audio fica na mesma mensagem
