"""API do app (/assistant/*) com a DeepInfra simulada caindo e voltando."""
import pytest
from sqlalchemy import func, select

from app.database import SessionLocal
from app.models import AIPendingRequest, ChatMedia, SystemSetting, TelegramConversationMessage, User
from app.services import ai_queue, llm_client
from test_ai_resilience import DeepInfra
from test_mobile_api import auth, create_account_fixture, login


@pytest.fixture
def app_env(client, monkeypatch, tmp_path):
    ai_queue.circuit.reset()
    monkeypatch.setenv("CHAT_MEDIA_STORAGE_DIR", str(tmp_path))
    monkeypatch.setattr(llm_client, "_sleep", lambda s: None)
    monkeypatch.setattr("app.services.telegram_agent._extract_memories", lambda *a, **k: None)
    fake = DeepInfra()
    monkeypatch.setattr(llm_client.httpx, "post", fake.post)
    monkeypatch.setattr(ai_queue.httpx, "get", fake.get)
    create_account_fixture()
    with SessionLocal() as db:
        db.add_all([SystemSetting(key="deepinfra_api_key", value="secret", is_secret=True),
                    SystemSetting(key="deepinfra_model", value="deepseek"),
                    SystemSetting(key="audio_transcription_model", value="openai/whisper-large-v3-turbo")])
        db.commit()
    token = login(client)
    yield client, auth(token), fake
    ai_queue.circuit.reset()


def chat_rows():
    with SessionLocal() as db:
        return [(r.role, r.status, r.channel) for r in db.scalars(
            select(TelegramConversationMessage).order_by(TelegramConversationMessage.id))]


def test_app_message_is_saved_first_and_client_id_is_idempotent(app_env):
    client, headers, deepinfra = app_env
    deepinfra.up = True
    deepinfra.reply = "Oi! Tudo certo."
    first = client.post("/api/v1/assistant/messages", headers=headers, json={"message": "oi", "client_id": "c-1"})
    again = client.post("/api/v1/assistant/messages", headers=headers, json={"message": "oi", "client_id": "c-1"})
    assert first.status_code == 200 and first.json()["status"] == "done" and first.json()["reply"] == "Oi! Tudo certo."
    assert again.json()["duplicate"] is True and again.json()["reply"] == "Oi! Tudo certo."
    assert len(deepinfra.posts) == 1  # reenvio nao chama a IA de novo
    assert chat_rows() == [("user", "done", "app"), ("assistant", "done", "app")]


def test_app_message_with_ai_down_returns_notice_and_resumes_on_history_poll(app_env):
    client, headers, deepinfra = app_env
    sent = client.post("/api/v1/assistant/messages", headers=headers, json={"message": "ta ai?", "client_id": "c-2"})
    body = sent.json()
    assert sent.status_code == 200 and body["status"] == "pending_ai" and body["reply"] == ai_queue.QUEUED_FIRST
    history = client.get("/api/v1/assistant/history", headers=headers).json()
    assert history["ai_pending"] is True
    assert [(i["role"], i["status"]) for i in history["items"]] == [("user", "pending_ai"), ("assistant", "notice")]
    # reenvio do app (timeout) com a mesma chave: nada duplicado
    again = client.post("/api/v1/assistant/messages", headers=headers, json={"message": "ta ai?", "client_id": "c-2"})
    assert again.json()["duplicate"] is True and again.json()["status"] == "pending_ai"

    deepinfra.up = True
    deepinfra.reply = "Voltei! Estou aqui e funcionando."
    ai_queue.circuit.next_probe_at = 0  # passou a espera de 1 a 2 min
    client.get("/api/v1/assistant/history", headers=headers)  # o polling do app dispara a retomada
    history = client.get("/api/v1/assistant/history", headers=headers).json()
    assert history["ai_pending"] is False
    assert [(i["role"], i["status"], i["content"]) for i in history["items"]] == [
        ("user", "done", "ta ai?"), ("assistant", "notice", ai_queue.QUEUED_FIRST),
        ("assistant", "done", "Voltei! Estou aqui e funcionando.")]
    assert all(i["channel"] == "app" for i in history["items"])


def test_app_audio_with_ai_down_is_queued_and_transcribed_on_resume(app_env):
    client, headers, deepinfra = app_env
    upload = client.post("/api/v1/assistant/media/audio", headers={**headers, "Idempotency-Key": "a-1"},
                         files={"file": ("a.m4a", b"audio-bytes", "audio/mp4")})
    assert upload.status_code == 202
    with SessionLocal() as db:
        request = db.scalar(select(AIPendingRequest))
        assert request.kind == "audio" and request.channel == "app" and request.status == "pending"
        assert db.scalar(select(ChatMedia.storage_key)) == request.media_key
    assert chat_rows() == [("user", "pending_ai", "app"), ("assistant", "notice", "app")]

    deepinfra.up = True
    deepinfra.reply = "Voltei! Anotei o que voce falou."
    ai_queue.circuit.next_probe_at = 0
    client.get("/api/v1/assistant/history", headers=headers)
    assert deepinfra.media_calls == ["audio"]
    history = client.get("/api/v1/assistant/history", headers=headers).json()["items"]
    assert [(i["role"], i["status"]) for i in history] == [("user", "done"), ("assistant", "notice"), ("assistant", "done")]
    assert history[0]["media"][0]["transcript"] == deepinfra.transcript
    with SessionLocal() as db:
        assert db.scalar(select(func.count(ChatMedia.id)).where(ChatMedia.kind == "audio_user")) == 1


def test_app_agent_down_after_transcription_keeps_the_transcript(app_env, monkeypatch):
    client, headers, deepinfra = app_env
    deepinfra.up = True
    real = deepinfra.post

    def agent_down(url, **kwargs):
        if "/inference/" in url:
            return real(url, **kwargs)
        import httpx
        raise httpx.ConnectError("sem rota", request=httpx.Request("POST", url))
    monkeypatch.setattr(llm_client.httpx, "post", agent_down)
    client.post("/api/v1/assistant/media/audio", headers={**headers, "Idempotency-Key": "a-2"},
                files={"file": ("a.m4a", b"audio-bytes", "audio/mp4")})
    with SessionLocal() as db:
        assert db.scalar(select(AIPendingRequest.status)) == "pending"
        assert db.scalar(select(ChatMedia.transcript)) == deepinfra.transcript
    monkeypatch.setattr(llm_client.httpx, "post", real)
    deepinfra.reply = "Voltei!"
    ai_queue.circuit.next_probe_at = 0
    client.get("/api/v1/assistant/history", headers=headers)
    assert deepinfra.media_calls == ["audio"]  # nao transcreveu de novo
    with SessionLocal() as db:
        assert db.scalar(select(AIPendingRequest.status)) == "done"
