"""Fila de mensagens recebidas com a DeepInfra fora do ar e retomada automatica.

Fluxo: a mensagem do usuario ja esta gravada (antes de chamar a IA). Se a DeepInfra cair (timeout,
sem conexao, 429/5xx), a mensagem fica ``pending_ai``, entra em ``ai_pending_requests`` e o usuario
recebe na hora uma resposta natural avisando que a IA esta fora e que o pedido sera atendido quando
ela voltar. O worker do Telegram chama ``process_pending`` a cada volta do polling: com espera de 1 a
2 minutos ele testa a DeepInfra e, quando ela responde, processa a fila em ordem. Antes de agir o modelo
recebe o que mudou no banco desde a mensagem, para nao repetir algo que o usuario ja fez pela web.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
import time
from typing import Callable
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import AIPendingRequest, TelegramConversationMessage, Transaction, User

logger = logging.getLogger("vitoria.bot.ai_queue")

PROBE_URL = "https://api.deepinfra.com/v1/models"
PROBE_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
PROBE_MIN_INTERVAL_S = 60.0
PROBE_MAX_INTERVAL_S = 120.0
EXPIRE_AFTER = timedelta(hours=24)
STALE_PROCESSING = timedelta(minutes=10)
LOCAL_TZ = ZoneInfo("America/Sao_Paulo")

_clock: Callable[[], float] = time.monotonic  # substituivel nos testes


class _Circuit:
    """Estado em memoria do worker: evita esperar o timeout da DeepInfra a cada mensagem durante a queda."""

    def __init__(self) -> None:
        self.down_since: float | None = None
        self.next_probe_at: float = 0.0
        self.interval: float = PROBE_MIN_INTERVAL_S

    def reset(self) -> None:
        self.__init__()


circuit = _Circuit()


def is_down() -> bool:
    return circuit.down_since is not None


def mark_down() -> None:
    now = _clock()
    if circuit.down_since is None:
        circuit.down_since = now
        circuit.interval = PROBE_MIN_INTERVAL_S
        logger.warning("deepinfra_marked_down")
    circuit.next_probe_at = now + circuit.interval


def mark_up() -> None:
    if circuit.down_since is not None:
        logger.info("deepinfra_back_up down_for_s=%s", int(_clock() - circuit.down_since))
    circuit.reset()


def _probe_failed() -> None:
    circuit.interval = min(circuit.interval * 2, PROBE_MAX_INTERVAL_S)
    circuit.next_probe_at = _clock() + circuit.interval
    if circuit.down_since is None:
        circuit.down_since = _clock()


def probe(db: Session) -> bool:
    """Teste barato de disponibilidade (lista de modelos, sem gerar tokens). Nunca registra a chave."""
    from app.services.llm_client import load_llm_config
    config = load_llm_config(db)
    if config is None:
        return False
    try:
        response = httpx.get(PROBE_URL, headers={"Authorization": f"Bearer {config.token}"}, timeout=PROBE_TIMEOUT)
    except httpx.HTTPError as exc:
        logger.info("deepinfra_probe_failed error=%s", type(exc).__name__)
        return False
    if response.status_code >= 500 or response.status_code == 429:
        logger.info("deepinfra_probe_failed status=%s", response.status_code)
        return False
    return True


def has_pending(db: Session, user_id: int) -> bool:
    return db.scalar(select(AIPendingRequest.id).where(
        AIPendingRequest.user_id == user_id,
        AIPendingRequest.status.in_(["pending", "processing"])).limit(1)) is not None


QUEUED_FIRST = ("Estou sem acesso \u00e0 minha intelig\u00eancia artificial neste momento \U0001F615 "
                "Guardei sua mensagem e vou cuidar dela assim que o servi\u00e7o voltar, n\u00e3o precisa repetir. "
                "Se for urgente, d\u00e1 para lan\u00e7ar pela interface web.")
QUEUED_MORE = ("Ainda estou sem IA por aqui. Guardei esta mensagem tamb\u00e9m e respondo tudo na ordem "
               "assim que eu voltar.")


def queue_message(db: Session, user: User, user_row: TelegramConversationMessage, prompt: str,
                  channel: str, reference_date, error: Exception | None = None, kind: str = "text",
                  media_key: str | None = None, media_mime: str | None = None, media_name: str | None = None,
                  caption: str | None = None) -> str:
    """Marca a mensagem ja gravada como pendente e devolve o aviso natural para o usuario.

    Para midia (audio/foto/PDF) o arquivo ja esta guardado em ``media_key`` e e reprocessado na retomada.
    """
    already = has_pending(db, user.id)
    user_row.status = "pending_ai"
    db.add(AIPendingRequest(user_id=user.id, message_id=user_row.id, channel=channel, prompt=prompt[:8000],
                            reference_date=reference_date or date.today(), kind=kind, media_key=media_key,
                            media_mime=media_mime, media_name=(media_name or None) and media_name[:180],
                            caption=(caption or None) and caption[:500],
                            last_error=(type(error).__name__ if error else None)))
    reply = QUEUED_MORE if already else QUEUED_FIRST
    # "notice" fica no chat, mas fora da janela do modelo (so entra status done).
    db.add(TelegramConversationMessage(user_id=user.id, role="assistant", content=reply, channel=channel,
                                       status="notice"))
    db.commit()
    logger.warning("ai_message_queued user_id=%s message_id=%s channel=%s kind=%s", user.id, user_row.id, channel, kind)
    return reply


def _local(moment: datetime) -> str:
    return moment.replace(tzinfo=ZoneInfo("UTC")).astimezone(LOCAL_TZ).strftime("%d/%m %H:%M")


def _changes_since(db: Session, user: User, since: datetime) -> str:
    rows = db.scalars(select(Transaction).where(
        Transaction.created_by_id == user.id,
        Transaction.created_at >= since - timedelta(minutes=1),
    ).order_by(Transaction.id.asc()).limit(20)).all()
    if not rows:
        return "Nenhum lancamento foi criado por ele desde essa mensagem."
    items = [f"- {item.transaction_date.isoformat()} {item.transaction_type.value} {item.description!r} "
             f"R$ {item.amount} (origem {item.source})" for item in rows]
    return "Lancamentos criados por ele desde essa mensagem (inclusive pela web):\n" + "\n".join(items)


RESUME_FIRST_MARK = "Voce acabou de voltar."


def is_first_resume(note: str | None) -> bool:
    return bool(note) and RESUME_FIRST_MARK in note


def resume_note(db: Session, user: User, request: AIPendingRequest, first: bool) -> str:
    sent = _local(request.created_at)
    opening = (
        f"{RESUME_FIRST_MARK} Comece a resposta dizendo de forma natural e breve que voltou e ja esta "
        "operacional de novo (ex.: 'Voltei!'). "
        if first else "Voce ja avisou que voltou; nao repita isso. "
    )
    return f"""RETOMADA APOS QUEDA DA IA:
Esta mensagem foi enviada pelo usuario em {sent} (horario de Brasilia), quando voce estava sem acesso a IA;
ele foi avisado de que voce responderia quando o servico voltasse. {opening}
Antes de executar o pedido, verifique se ele ja foi feito nesse meio tempo (o usuario pode ter feito pela
interface web). {_changes_since(db, user, request.created_at)}
Se o pedido ja estiver feito, nao repita a acao: responda naturalmente que verificou e que ja esta feito.
Se nao estiver, atenda normalmente (as gravacoes continuam pedindo confirmacao) e conte o resultado.
Se for so um cumprimento ou uma pergunta se voce esta ativa, diga que voltou e esta funcionando.
Fale como a Vitoria, nunca como mensagem de sistema."""


EXPIRED_REPLY = ("Voltei, j\u00e1 estou funcionando de novo! Voc\u00ea tinha me pedido \u201c{snippet}\u201d em {sent}, "
                 "mas faz mais de um dia. Para n\u00e3o fazer nada desatualizado, me confirma se ainda quer "
                 "que eu fa\u00e7a isso?")
FAILED_REPLY = ("Voltei, mas n\u00e3o consegui tratar com seguran\u00e7a o seu pedido \u201c{snippet}\u201d. "
                "Nenhum lan\u00e7amento foi feito; pode me mandar de novo?")


def _snippet(text: str) -> str:
    clean = " ".join((text or "").split())
    return clean if len(clean) <= 80 else clean[:80].rstrip() + "\u2026"


Deliver = Callable[[User, str, object], None]


def process_pending(session_factory, deliver: Deliver, turn=None, now: datetime | None = None,
                    force: bool = False, user_id: int | None = None, channels: set[str] | None = None) -> int:
    """Processa a fila quando a DeepInfra voltar. ``deliver(user, channel, reply)`` envia no canal.

    ``turn(db, user, request, row, note)`` roda o agente; por padrao usa o mesmo caminho do Telegram.
    ``user_id``/``channels`` restringem a fila (a API do app retoma so as mensagens do app de quem esta
    com o chat aberto). Cada pedido e reservado com UPDATE ... WHERE status='pending': o worker do Telegram
    e a API podem rodar ao mesmo tempo sem processar a mesma mensagem duas vezes.
    Retorna quantas mensagens foram respondidas.
    """
    from app.services.chat_media import MediaServiceDown
    from app.services.telegram_ai import AIServiceDown
    if turn is None:
        from app.automation.telegram_bot import resume_turn as turn
    now = now or datetime.utcnow()
    if is_down() and not force and _clock() < circuit.next_probe_at:
        return 0
    with session_factory() as db:
        for stale in db.scalars(select(AIPendingRequest).where(
                AIPendingRequest.status == "processing",
                AIPendingRequest.processed_at < now - STALE_PROCESSING)).all():
            stale.status = "pending"  # worker caiu no meio; a confirmacao das gravacoes evita duplicar
        db.commit()
        query = select(AIPendingRequest.id).where(AIPendingRequest.status == "pending")
        if user_id is not None:
            query = query.where(AIPendingRequest.user_id == user_id)
        if channels:
            query = query.where(AIPendingRequest.channel.in_(sorted(channels)))
        ids = db.scalars(query.order_by(AIPendingRequest.id.asc())).all()
        if not ids:
            return 0
        if not probe(db):
            _probe_failed()
            return 0
    mark_up()
    done = 0
    greeted: set[int] = set()
    for request_id in ids:
        with session_factory() as db:
            request = db.get(AIPendingRequest, request_id)
            if request is None or request.status != "pending":
                continue
            if db.scalar(select(AIPendingRequest.id).where(  # ordem por usuario: um pedido anterior vem antes
                    AIPendingRequest.user_id == request.user_id, AIPendingRequest.id < request_id,
                    AIPendingRequest.status.in_(["pending", "processing"])).limit(1)) is not None:
                continue
            claimed = db.execute(update(AIPendingRequest).where(
                AIPendingRequest.id == request_id, AIPendingRequest.status == "pending",
            ).values(status="processing", attempts=AIPendingRequest.attempts + 1, processed_at=now)).rowcount
            db.commit()
            if not claimed:
                continue  # outro processo pegou este pedido
            db.refresh(request)
            user = db.get(User, request.user_id)
            row = db.get(TelegramConversationMessage, request.message_id)
            if user is None or row is None or not user.is_active:
                request.status = "failed"
                db.commit()
                continue
            first = user.id not in greeted
            if now - request.created_at > EXPIRE_AFTER:
                reply: object = EXPIRED_REPLY.format(snippet=_snippet(row.content), sent=_local(request.created_at))
                if not first:
                    reply = str(reply).replace("Voltei, j\u00e1 estou funcionando de novo! ", "")
                row.status = "done"
                request.status = "expired"
                request.processed_at = now
                db.add(TelegramConversationMessage(user_id=user.id, role="assistant", content=str(reply),
                                                   channel=request.channel))
                db.commit()
            else:
                try:
                    reply = turn(db, user, request, row, resume_note(db, user, request, first))
                except (AIServiceDown, MediaServiceDown) as exc:
                    db.rollback()
                    request = db.get(AIPendingRequest, request_id)
                    request.status = "pending"
                    request.last_error = type(exc).__name__
                    row = db.get(TelegramConversationMessage, request.message_id)
                    row.status = "pending_ai"
                    db.commit()
                    mark_down()
                    logger.warning("ai_resume_failed_still_down request_id=%s", request_id)
                    return done
                except Exception as exc:
                    db.rollback()
                    logger.exception("ai_resume_failed request_id=%s", request_id)
                    request = db.get(AIPendingRequest, request_id)
                    row = db.get(TelegramConversationMessage, request.message_id)
                    request.status = "failed"
                    request.last_error = type(exc).__name__
                    row.status = "error"
                    reply = FAILED_REPLY.format(snippet=_snippet(row.content))
                    db.add(TelegramConversationMessage(user_id=user.id, role="assistant", content=reply,
                                                       channel=request.channel))
                    db.commit()
                else:
                    request = db.get(AIPendingRequest, request_id)
                    request.status = "done"
                    request.processed_at = datetime.utcnow()
                    db.commit()
            greeted.add(user.id)
            channel = request.channel
            try:
                deliver(user, channel, reply)
            except Exception:
                logger.exception("ai_resume_deliver_failed request_id=%s", request_id)
            done += 1
    return done
