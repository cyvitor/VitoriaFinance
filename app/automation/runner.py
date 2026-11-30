from datetime import datetime
import time
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select

from app.automation.telegram_bot import handle_callback, handle_message, removes_keyboard
from app.services.fixed_bills import send_daily_reminders
from app.services.telegram_media import deliver_voice
from app.database import SessionLocal
from app.integrations.telegram import TelegramClient, chat_action
from app.logging_config import configure_bot_logging
from app.models import SystemSetting, TelegramLink, TelegramProcessedUpdate
from app.services import ai_queue

logger = configure_bot_logging()


def load_telegram_token() -> str | None:
    with SessionLocal() as db:
        return db.scalar(select(SystemSetting.value).where(SystemSetting.key == "telegram_bot_token"))


def process_callback(client: TelegramClient, update: dict, callback: dict) -> None:
    update_key = str(update["update_id"])
    with SessionLocal() as db:
        if db.scalar(select(TelegramProcessedUpdate.id).where(TelegramProcessedUpdate.update_id == update_key)):
            return
        reply = handle_callback(db, callback)
        db.add(TelegramProcessedUpdate(update_id=update_key))
        db.commit()
    try:
        client.answer_callback_query(callback["id"])
    except Exception:
        logger.warning("telegram_answer_callback_failed update_id=%s", update_key)
    chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id") or (callback.get("from") or {}).get("id")
    message_id = (callback.get("message") or {}).get("message_id")
    if chat_id and message_id and removes_keyboard(str(callback.get("data") or "")):
        try:
            client.clear_keyboard(chat_id, message_id)
        except Exception:
            logger.warning("telegram_clear_keyboard_failed update_id=%s", update_key)
    if chat_id and reply:
        client.send_reply(chat_id, reply)


def telegram_deliver(client, session_factory=SessionLocal):
    """Entrega no Telegram a resposta de uma mensagem que estava na fila da IA."""
    def deliver(user, channel, reply) -> None:
        if channel != "telegram":
            return  # app/web leem a resposta do historico gravado
        with session_factory() as db:
            chat_id = db.scalar(select(TelegramLink.telegram_chat_id).where(TelegramLink.user_id == user.id))
        if chat_id:
            client.send_reply(chat_id, reply)
    return deliver


def resume_pending(client, session_factory=SessionLocal) -> int:
    try:
        return ai_queue.process_pending(session_factory, telegram_deliver(client, session_factory))
    except Exception:
        logger.exception("ai_pending_cycle_failed")
        return 0


def process_message(client, update: dict, message: dict, session_factory=SessionLocal) -> bool:
    """Atende uma mensagem: indicador de digitacao, resposta em texto e, para mensagem de voz, a resposta falada."""
    logger.debug("telegram_message_received update_id=%s telegram_user_id=%s text=%r",
                 update.get("update_id"), (message.get("from") or {}).get("id"), message.get("text"))
    update_key = str(update["update_id"])
    chat_id = message["chat"]["id"]
    with chat_action(client, chat_id, "typing"):  # "digitando..." enquanto transcreve, le a imagem ou consulta a IA
        with session_factory() as db:
            if db.scalar(select(TelegramProcessedUpdate.id).where(TelegramProcessedUpdate.update_id == update_key)):
                return False
            response = handle_message(db, message, media_client=client)
            db.add(TelegramProcessedUpdate(update_id=update_key))
            db.commit()
    logger.debug("telegram_message_reply update_id=%s telegram_user_id=%s reply=%r",
                 update.get("update_id"), (message.get("from") or {}).get("id"), response)
    client.send_reply(chat_id, response)
    deliver_voice(client, chat_id, response, session_factory)
    return True


def run() -> None:
    token = load_telegram_token()
    if not token:
        raise SystemExit("Configure o token do Telegram em Configuracoes globais antes de iniciar o worker.")
    client = TelegramClient(token)
    offset = None
    logger.info("Worker de automacao iniciado; aguardando mensagens do Telegram.")
    while True:
        try:
            try:
                with SessionLocal() as db:
                    send_daily_reminders(db, client.send_reply, datetime.now(ZoneInfo("America/Sao_Paulo")))
            except Exception:
                logger.exception("bill_reminder_cycle_failed")
            resume_pending(client)  # DeepInfra voltou? responde a fila antes das mensagens novas
            for update in client.get_updates(offset=offset):
                offset = update["update_id"] + 1
                callback = update.get("callback_query")
                if callback:
                    process_callback(client, update, callback)
                    continue
                message = update.get("message")
                if not message:
                    continue
                resume_pending(client)
                process_message(client, update, message)
        except KeyboardInterrupt:
            logger.info("Worker encerrado.")
            return
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 409:
                logger.critical(
                    "Telegram recusou o long polling: outro worker esta usando o mesmo token. "
                    "Pare o bot duplicado ou configure tokens diferentes para producao e homologacao."
                )
                return
            logger.exception("Erro HTTP no polling do Telegram; nova tentativa em 5 segundos.")
            time.sleep(5)
        except Exception:
            logger.exception("Erro no polling do Telegram; nova tentativa em 5 segundos.")
            time.sleep(5)


if __name__ == "__main__":
    run()
