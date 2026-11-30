"""Audio, fotos e documentos recebidos pelo Telegram.

Usa a mesma transcricao (Whisper), a mesma leitura de comprovantes e o mesmo agente do app, sempre na
area padrao do usuario. O audio/imagem original entra no historico compartilhado (ChatMedia) para
aparecer tambem no app. Os botoes de confirmar/cancelar sao os mesmos do fluxo de texto.
"""
from dataclasses import dataclass
from datetime import datetime
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.integrations.telegram import TelegramDownloadError, chat_action
from app.logging_config import get_bot_logger
from app.models import ChatMedia, TelegramConversationMessage, User
from app.services import chat_media
from app.services.chat_media import (IMAGE_TRANSCRIPT_PREFIX, MAX_MEDIA_BYTES, MediaNotConfigured,
                                     MediaProcessingError, MediaServiceDown, describe_receipt, looks_like_noise,
                                     read_bytes, store_bytes, synthesize_speech, transcribe_audio)
from app.services.fixed_bills import BotReply

logger = get_bot_logger()

MAX_AUDIO_SECONDS = 300
MIN_AUDIO_SECONDS = 1
MIN_AUDIO_BYTES = 800
VOICE_REPLY_MAX_CHARS = 700
ECHO_MAX_CHARS = 280

MSG_TOO_BIG = "Esse arquivo \u00e9 grande demais (limite de 12 MB). Pode enviar um menor?"
MSG_TOO_LONG = "Esse \u00e1udio passa de 5 minutos. Pode dividir em partes menores ou me escrever o essencial?"
MSG_NOISE = ("N\u00e3o consegui ouvir fala clara nesse \u00e1udio \U0001f642 Pode gravar de novo, um pouco mais perto do "
             "microfone, ou me escrever o que precisa?")
MSG_DOWNLOAD = "N\u00e3o consegui baixar esse arquivo do Telegram agora. Pode enviar de novo?"
MSG_AUDIO_FORMAT = "N\u00e3o reconheci o formato desse \u00e1udio. Envie uma mensagem de voz ou um arquivo MP3, M4A, OGG ou WAV."
MSG_AUDIO_OFF = "O reconhecimento de \u00e1udio ainda n\u00e3o est\u00e1 configurado no sistema. Por enquanto, me escreva a mensagem."
MSG_AUDIO_FAIL = "N\u00e3o consegui transcrever esse \u00e1udio agora. Tente de novo em instantes ou me escreva a mensagem."
MSG_IMAGE_OFF = "A leitura de imagens ainda n\u00e3o est\u00e1 configurada no sistema. Por enquanto, me escreva os dados do gasto."
MSG_IMAGE_FAIL = ("N\u00e3o consegui ler essa imagem. Tente uma foto mais n\u00edtida, com o comprovante inteiro e boa luz, "
                  "ou me escreva os dados.")
MSG_IMAGE_FORMAT = "Esse formato de imagem n\u00e3o \u00e9 suportado. Envie como foto ou como JPG, PNG ou WebP."
MSG_PDF_UNREADABLE = ("Não consegui ler o texto desse PDF. Se for um extrato ou um comprovante, "
                       "me diga qual dos dois, ou envie uma foto.")
MSG_FILE = "N\u00e3o sei ler esse tipo de arquivo. Envie um \u00e1udio, uma foto de comprovante ou escreva sua mensagem."

AUDIO_MIME_ALIASES = {
    "audio/mp3": "audio/mpeg", "audio/x-mp3": "audio/mpeg", "audio/mpeg3": "audio/mpeg",
    "audio/x-m4a": "audio/mp4", "audio/m4a": "audio/mp4", "audio/x-opus+ogg": "audio/ogg", "audio/opus": "audio/ogg",
    "audio/vnd.wave": "audio/wav", "audio/wave": "audio/wav", "audio/x-wav": "audio/wav", "audio/vorbis": "audio/ogg",
}
AUDIO_SUPPORTED = {"audio/mp4", "audio/mpeg", "audio/wav", "audio/aac", "audio/ogg", "audio/webm"}
AUDIO_EXTENSIONS = {"ogg": "audio/ogg", "oga": "audio/ogg", "opus": "audio/ogg", "mp3": "audio/mpeg", "m4a": "audio/mp4",
                    "mp4": "audio/mp4", "wav": "audio/wav", "aac": "audio/aac", "webm": "audio/webm"}
IMAGE_SUPPORTED = {"image/jpeg", "image/png", "image/webp"}


@dataclass
class VoiceBotReply(BotReply):
    """Resposta em texto (com botoes) que tambem ganhara uma mensagem de voz depois de enviada."""
    voice_text: str | None = None
    user_id: int | None = None
    message_id: int | None = None  # mensagem do assistente a que o audio pertence


def _audio_mime(mime: str | None, name: str | None) -> str | None:
    mime = (mime or "").lower().split(";", 1)[0].strip()
    mime = AUDIO_MIME_ALIASES.get(mime, mime)
    if mime in AUDIO_SUPPORTED:
        return mime
    extension = (name or "").rsplit(".", 1)[-1].lower() if "." in (name or "") else ""
    return AUDIO_EXTENSIONS.get(extension)


def _image_mime(mime: str | None) -> str | None:
    mime = (mime or "").lower().split(";", 1)[0].strip()
    mime = "image/jpeg" if mime == "image/jpg" else mime
    return mime if mime in IMAGE_SUPPORTED else None


def incoming_media(message: dict) -> dict | None:
    """Descreve o anexo da mensagem: kind audio/image/pdf/file, ou None se nao houver anexo conhecido."""
    voice = message.get("voice")
    if voice and voice.get("file_id"):
        return {"kind": "audio", "voice": True, "file_id": voice["file_id"], "size": voice.get("file_size"),
                "duration": voice.get("duration"), "mime": voice.get("mime_type") or "audio/ogg", "name": "voz.ogg"}
    audio = message.get("audio")
    if audio and audio.get("file_id"):
        return {"kind": "audio", "voice": False, "file_id": audio["file_id"], "size": audio.get("file_size"),
                "duration": audio.get("duration"), "mime": audio.get("mime_type"), "name": audio.get("file_name") or "audio"}
    photos = message.get("photo")
    if photos:
        best = max(photos, key=lambda item: (item.get("file_size") or 0, (item.get("width") or 0) * (item.get("height") or 0)))
        return {"kind": "image", "voice": False, "file_id": best["file_id"], "size": best.get("file_size"),
                "mime": "image/jpeg", "name": "foto.jpg"}
    document = message.get("document")
    if document and document.get("file_id"):
        mime = (document.get("mime_type") or "").lower()
        base = {"voice": False, "file_id": document["file_id"], "size": document.get("file_size"), "mime": mime,
                "name": document.get("file_name") or "arquivo"}
        if mime.startswith("audio/") or _audio_mime(None, base["name"]):
            return {**base, "kind": "audio", "duration": None}
        if mime.startswith("image/"):
            return {**base, "kind": "image"}
        if mime == "application/pdf":
            return {**base, "kind": "pdf"}
        return {**base, "kind": "file"}
    return None


def _last_message_id(db: Session, user_id: int) -> int:
    return db.scalar(select(TelegramConversationMessage.id).where(
        TelegramConversationMessage.user_id == user_id).order_by(TelegramConversationMessage.id.desc())) or 0


def _persist(db: Session, user: User, before_id: int, stored: str, reply_text: str, kind: str, data: bytes,
             filename: str, mime: str, transcript: str) -> int | None:
    """Anexa o original ao historico compartilhado; devolve o id da resposta do assistente."""
    try:
        user_row = db.scalar(select(TelegramConversationMessage).where(
            TelegramConversationMessage.user_id == user.id, TelegramConversationMessage.role == "user",
            TelegramConversationMessage.id > before_id).order_by(TelegramConversationMessage.id.asc()))
        if user_row is None:  # fluxos locais (contas fixas) nao gravam historico sozinhos
            user_row = TelegramConversationMessage(user_id=user.id, role="user", content=stored[:4000], channel="telegram")
            db.add(user_row)
            db.flush()
            db.add(TelegramConversationMessage(user_id=user.id, role="assistant", content=reply_text[:4000], channel="telegram"))
            db.flush()
        db.add(ChatMedia(user_id=user.id, message_id=user_row.id, kind=kind, storage_key=store_bytes(data, mime),
                         filename=filename[:180], mime_type=mime, transcript=transcript))
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("telegram_media_persist_failed user_id=%s kind=%s", user.id, kind)
        return None
    return db.scalar(select(TelegramConversationMessage.id).where(
        TelegramConversationMessage.user_id == user.id, TelegramConversationMessage.role == "assistant",
        TelegramConversationMessage.id > before_id).order_by(TelegramConversationMessage.id.desc()))


def _split(reply) -> tuple[str, list | None]:
    return (reply, None) if isinstance(reply, str) else (reply.text, reply.keyboard)


def _snippet(text: str) -> str:
    clean = re.sub(r"[*_`]+", "", " ".join(text.split()))
    return clean if len(clean) <= ECHO_MAX_CHARS else clean[:ECHO_MAX_CHARS].rstrip() + "\u2026"


def handle_media(db: Session, user: User, message: dict, media: dict, client, message_date) -> str | BotReply:
    kind = media["kind"]
    if kind == "pdf":
        if client is None:
            return MSG_DOWNLOAD
        return _handle_pdf(db, user, message, media, client, message_date)
    if kind == "file":
        return MSG_FILE
    if client is None:
        return MSG_DOWNLOAD
    if media.get("size") and media["size"] > MAX_MEDIA_BYTES:
        return MSG_TOO_BIG
    try:
        return _handle_audio(db, user, media, client, message_date) if kind == "audio" \
            else _handle_image(db, user, message, media, client, message_date)
    except Exception as exc:
        db.rollback()
        from app.automation.telegram_bot import agent_error_message
        return agent_error_message(user.id, exc)


def _handle_audio(db: Session, user: User, media: dict, client, message_date) -> str | BotReply:
    from app.automation import telegram_bot
    duration = media.get("duration") or 0
    if duration and duration > MAX_AUDIO_SECONDS:
        return MSG_TOO_LONG
    if duration and duration < MIN_AUDIO_SECONDS:
        return MSG_NOISE
    mime = _audio_mime(media.get("mime"), media.get("name"))
    if not mime:
        return MSG_AUDIO_FORMAT
    try:
        data, _path = client.download_file(media["file_id"], MAX_MEDIA_BYTES)
    except TelegramDownloadError:
        return MSG_DOWNLOAD
    if len(data) < MIN_AUDIO_BYTES:
        return MSG_NOISE
    name = media.get("name") or "voz.ogg"
    if _ai_unavailable(db, user):
        return _queue_media(db, user, "audio", data, mime, name, "", message_date)
    try:
        transcript = transcribe_audio(db, data, media.get("name") or "audio", mime)
    except MediaNotConfigured:
        return MSG_AUDIO_OFF
    except MediaServiceDown as exc:
        return _queue_media(db, user, "audio", data, mime, name, "", message_date, exc)
    except MediaProcessingError as exc:
        return MSG_NOISE if "identificar fala" in str(exc) else MSG_AUDIO_FAIL
    if looks_like_noise(transcript, duration or None):
        logger.info("telegram_audio_rejected_as_noise user_id=%s chars=%s", user.id, len(transcript))
        return MSG_NOISE
    echo = f"\U0001f399\ufe0f Entendi: \u201c{_snippet(transcript)}\u201d"
    stored = f"\u00c1udio enviado. Transcri\u00e7\u00e3o: {transcript}"
    before_id = _last_message_id(db, user.id)
    db.info.pop("bot_write_flow", None)
    try:
        reply = telegram_bot.text_turn(db, user, transcript, message_date, stored_user_content=stored)
    except Exception as exc:
        db.rollback()
        return f"{echo}\n\n{telegram_bot.agent_error_message(user.id, exc)}"
    reply_text, keyboard = _split(reply)
    assistant_id = _persist(db, user, before_id, stored, reply_text, "audio_user", data,
                            media.get("name") or "voz.ogg", mime, transcript)
    full = f"{echo}\n\n{reply_text}"
    # Voz so para conversa/consultoria: gasto em confirmacao (botoes) ou escrita no turno responde so em texto.
    if (media.get("voice") and len(reply_text) <= VOICE_REPLY_MAX_CHARS
            and not keyboard and not db.info.pop("bot_write_flow", False)):
        return VoiceBotReply(full, keyboard, voice_text=reply_text, user_id=user.id, message_id=assistant_id)
    return BotReply(full, keyboard)


def _document_reply(db: Session, user: User, extracted: str, message_date, caption: str = "",
                    stored: str | None = None, user_message: TelegramConversationMessage | None = None,
                    resume_note: str | None = None):
    """Extrato vira ajuste de saldo; comprovante segue o fluxo de um gasto; dúvida pergunta ao usuário."""
    from app.automation import telegram_bot
    from app.services.statement_balance import classify_financial_document
    from app.services.telegram_agent import receipt_prompt
    kind = classify_financial_document(extracted)
    body = f"{extracted}\n{caption}".strip()
    if kind == "statement":
        from app.services import statement_balance
        text, keyboard = statement_balance.prepare_from_document(db, user, body, message_date)
        return text, keyboard, "statement"
    if kind == "unknown":
        from app.services import statement_balance
        text, keyboard = statement_balance.ask_which(db, user, body, message_date)
        return text, keyboard, "unknown"
    prompt = receipt_prompt(extracted, caption)
    reply = telegram_bot.agent_turn(db, user, prompt[:4000], message_date, stored_user_content=stored,
                                    user_message=user_message, resume_note=resume_note)
    reply_text, keyboard = _split(reply)
    return reply_text, keyboard, "receipt"


def _handle_pdf(db: Session, user: User, message: dict, media: dict, client, message_date) -> str | BotReply:
    from app.services.statement_balance import StatementReadError, extract_pdf
    try:
        data, _path = client.download_file(media["file_id"], MAX_MEDIA_BYTES)
    except TelegramDownloadError:
        return MSG_DOWNLOAD
    try:
        text, images = extract_pdf(data)
    except StatementReadError:
        return MSG_PDF_UNREADABLE
    caption = " ".join((message.get("caption") or "").split())[:500]
    name = media.get("name") or "documento.pdf"
    if len(text) < 40 and images:
        image, mime = images[0]
        if _ai_unavailable(db, user):
            return _queue_media(db, user, "pdf", data, "application/pdf", name, caption, message_date)
        try:
            text = describe_receipt(db, image, mime)
        except MediaNotConfigured:
            return MSG_IMAGE_OFF
        except MediaServiceDown as exc:
            return _queue_media(db, user, "pdf", data, "application/pdf", name, caption, message_date, exc)
        except MediaProcessingError:
            text = text or ""
    if len((text or "").strip()) < 20:
        return MSG_PDF_UNREADABLE
    before_id = _last_message_id(db, user.id)
    stored = f"Documento enviado.\n{text[:3500]}" + (f"\nLegenda: {caption}" if caption else "")
    reply_text, keyboard, kind = _document_reply(db, user, text, message_date, caption, stored=stored[:4000])
    _persist(db, user, before_id, stored, reply_text, "statement_pdf" if kind == "statement" else "receipt_image",
             data, media.get("name") or "documento.pdf", "application/pdf", text[:4000])
    return BotReply(reply_text, keyboard)


def _handle_image(db: Session, user: User, message: dict, media: dict, client, message_date) -> str | BotReply:
    mime = _image_mime(media.get("mime"))
    if not mime:
        return MSG_IMAGE_FORMAT
    try:
        data, _path = client.download_file(media["file_id"], MAX_MEDIA_BYTES)
    except TelegramDownloadError:
        return MSG_DOWNLOAD
    caption = " ".join((message.get("caption") or "").split())[:500]
    name = media.get("name") or "foto.jpg"
    if _ai_unavailable(db, user):
        return _queue_media(db, user, "image", data, mime, name, caption, message_date)
    try:
        extracted = describe_receipt(db, data, mime)
    except MediaNotConfigured:
        return MSG_IMAGE_OFF
    except MediaServiceDown as exc:
        return _queue_media(db, user, "image", data, mime, name, caption, message_date, exc)
    except MediaProcessingError:
        return MSG_IMAGE_FAIL
    transcript = f"{IMAGE_TRANSCRIPT_PREFIX}{extracted}"
    stored = f"Comprovante enviado.\n{transcript}" + (f"\nLegenda: {caption}" if caption else "")
    before_id = _last_message_id(db, user.id)
    reply_text, keyboard, kind = _document_reply(db, user, extracted, message_date, caption, stored=stored[:4000])
    _persist(db, user, before_id, stored, reply_text,
             "statement_image" if kind == "statement" else "receipt_image",
             data, media.get("name") or "foto.jpg", mime, transcript)
    return BotReply(reply_text, keyboard)


QUEUED_LABEL = {"audio": "\u00c1udio enviado (aguardando a IA voltar para transcrever).",
                "image": "Comprovante enviado (aguardando a IA voltar para ler).",
                "pdf": "Documento enviado (aguardando a IA voltar para ler)."}
MEDIA_KIND = {"audio": "audio_user", "image": "receipt_image", "pdf": "receipt_image"}


def _ai_unavailable(db: Session, user: User) -> bool:
    """DeepInfra ja marcada como fora (ou pedidos anteriores na fila): nem tenta, guarda e avisa na hora."""
    from app.services import ai_queue
    return ai_queue.is_down() or ai_queue.has_pending(db, user.id)


def _queue_media(db: Session, user: User, kind: str, data: bytes, mime: str, name: str, caption: str,
                 message_date, error: Exception | None = None) -> str:
    """Guarda a midia (copia local, privada) e a mensagem antes de qualquer IA; a retomada reprocessa o arquivo."""
    from app.services import ai_queue
    db.rollback()
    if error is not None:
        ai_queue.mark_down()
    content = QUEUED_LABEL[kind] + (f"\nLegenda: {caption}" if caption else "")
    row = TelegramConversationMessage(user_id=user.id, role="user", content=content[:4000], channel="telegram",
                                      status="processing")
    db.add(row)
    db.flush()
    key = store_bytes(data, mime)
    db.add(ChatMedia(user_id=user.id, message_id=row.id, kind=MEDIA_KIND[kind], storage_key=key,
                     filename=name[:180], mime_type=mime, transcript=None))
    db.commit()
    return ai_queue.queue_message(db, user, row, "", "telegram", message_date, error, kind=kind, media_key=key,
                                  media_mime=mime, media_name=name, caption=caption)


def _resume_prefix(note: str | None, text: str) -> str:
    from app.services import ai_queue
    from app.services.telegram_agent import RESUME_LOCAL_PREFIX
    return RESUME_LOCAL_PREFIX + text if ai_queue.is_first_resume(note) else text


def _resume_local_reply(db: Session, user: User, row: TelegramConversationMessage, stored: str, reply_text: str,
                        note: str | None) -> str:
    """Resposta sem IA (ruido, extrato, PDF ilegivel) para uma midia da fila: fecha a conversa no historico."""
    reply_text = _resume_prefix(note, reply_text)
    row.content, row.status = stored[:4000], "done"
    db.add(TelegramConversationMessage(user_id=user.id, role="assistant", content=reply_text[:4000],
                                       channel=row.channel))
    db.commit()
    return reply_text


def _media_row(db: Session, row: TelegramConversationMessage, key: str | None) -> ChatMedia | None:
    return db.scalar(select(ChatMedia).where(ChatMedia.message_id == row.id, ChatMedia.storage_key == key))


def resume_media(db: Session, user: User, request, row: TelegramConversationMessage, note: str) -> str | BotReply:
    """Reprocessa audio/foto/PDF guardados na fila: transcricao/leitura e depois o mesmo agente.

    ``MediaServiceDown``/``AIServiceDown`` sobem para a fila tentar de novo; nada e gravado em dobro porque a
    mensagem do usuario e a mesma linha (``row``) e as gravacoes financeiras continuam pedindo confirmacao.
    """
    from app.automation import telegram_bot
    try:
        data = read_bytes(request.media_key or "")
    except (FileNotFoundError, OSError):
        return _resume_local_reply(db, user, row, row.content, MSG_DOWNLOAD, note)
    media = _media_row(db, row, request.media_key)
    caption = request.caption or ""
    when = request.reference_date
    if request.kind == "audio":
        try:
            transcript = transcribe_audio(db, data, request.media_name or "audio", request.media_mime)
        except MediaServiceDown:
            raise
        except MediaNotConfigured:
            return _resume_local_reply(db, user, row, row.content, MSG_AUDIO_OFF, note)
        except MediaProcessingError as exc:
            return _resume_local_reply(db, user, row, row.content,
                                       MSG_NOISE if "identificar fala" in str(exc) else MSG_AUDIO_FAIL, note)
        if looks_like_noise(transcript, None):
            return _resume_local_reply(db, user, row, row.content, MSG_NOISE, note)
        stored = f"\u00c1udio enviado. Transcri\u00e7\u00e3o: {transcript}"
        if media is not None:
            media.transcript = transcript
        reply = telegram_bot.agent_turn(db, user, transcript, when, stored_user_content=stored,
                                        user_message=row, resume_note=note)
        reply_text, keyboard = _split(reply)
        echo = f"\U0001f399\ufe0f Entendi: \u201c{_snippet(transcript)}\u201d"
        return BotReply(f"{echo}\n\n{reply_text}", keyboard)
    if request.kind == "pdf":
        from app.services.statement_balance import StatementReadError, extract_pdf
        try:
            text, images = extract_pdf(data)
        except StatementReadError:
            return _resume_local_reply(db, user, row, row.content, MSG_PDF_UNREADABLE, note)
        if len(text) < 40 and images:
            image, mime = images[0]
            try:
                text = describe_receipt(db, image, mime)
            except MediaServiceDown:
                raise
            except MediaNotConfigured:
                return _resume_local_reply(db, user, row, row.content, MSG_IMAGE_OFF, note)
            except MediaProcessingError:
                text = text or ""
        if len((text or "").strip()) < 20:
            return _resume_local_reply(db, user, row, row.content, MSG_PDF_UNREADABLE, note)
        extracted = text
        stored = f"Documento enviado.\n{text[:3500]}" + (f"\nLegenda: {caption}" if caption else "")
    else:
        try:
            extracted = describe_receipt(db, data, request.media_mime)
        except MediaServiceDown:
            raise
        except MediaNotConfigured:
            return _resume_local_reply(db, user, row, row.content, MSG_IMAGE_OFF, note)
        except MediaProcessingError:
            return _resume_local_reply(db, user, row, row.content, MSG_IMAGE_FAIL, note)
        stored = f"Comprovante enviado.\n{IMAGE_TRANSCRIPT_PREFIX}{extracted}" + (
            f"\nLegenda: {caption}" if caption else "")
    if media is not None:
        media.transcript = extracted[:4000]
    reply_text, keyboard, kind = _document_reply(db, user, extracted, when, caption, stored=stored[:4000],
                                                 user_message=row, resume_note=note)
    if kind != "receipt":  # extrato/duvida: fluxo local, sem agente
        if media is not None:
            media.kind = "statement_pdf" if request.kind == "pdf" else "statement_image"
        reply_text = _resume_local_reply(db, user, row, stored, reply_text, note)
    else:
        db.commit()
    return BotReply(reply_text, keyboard)


QUEUED_LABEL = {"audio": "\u00c1udio enviado (aguardando a IA voltar para transcrever).",
                "image": "Comprovante enviado (aguardando a IA voltar para ler).",
                "pdf": "Documento enviado (aguardando a IA voltar para ler)."}
MEDIA_KIND = {"audio": "audio_user", "image": "receipt_image", "pdf": "receipt_image"}


def _ai_unavailable(db: Session, user: User) -> bool:
    """DeepInfra ja marcada como fora (ou pedidos anteriores na fila): nem tenta, guarda e avisa na hora."""
    from app.services import ai_queue
    return ai_queue.is_down() or ai_queue.has_pending(db, user.id)


def _queue_media(db: Session, user: User, kind: str, data: bytes, mime: str, name: str, caption: str,
                 message_date, error: Exception | None = None) -> str:
    """Guarda a midia (copia local, privada) e a mensagem antes de qualquer IA; a retomada reprocessa o arquivo."""
    from app.services import ai_queue
    db.rollback()
    if error is not None:
        ai_queue.mark_down()
    content = QUEUED_LABEL[kind] + (f"\nLegenda: {caption}" if caption else "")
    row = TelegramConversationMessage(user_id=user.id, role="user", content=content[:4000], channel="telegram",
                                      status="processing")
    db.add(row)
    db.flush()
    key = store_bytes(data, mime)
    db.add(ChatMedia(user_id=user.id, message_id=row.id, kind=MEDIA_KIND[kind], storage_key=key,
                     filename=name[:180], mime_type=mime, transcript=None))
    db.commit()
    return ai_queue.queue_message(db, user, row, "", "telegram", message_date, error, kind=kind, media_key=key,
                                  media_mime=mime, media_name=name, caption=caption)


def _resume_prefix(note: str | None, text: str) -> str:
    from app.services import ai_queue
    from app.services.telegram_agent import RESUME_LOCAL_PREFIX
    return RESUME_LOCAL_PREFIX + text if ai_queue.is_first_resume(note) else text


def _resume_local_reply(db: Session, user: User, row: TelegramConversationMessage, stored: str, reply_text: str,
                        note: str | None) -> str:
    """Resposta sem IA (ruido, extrato, PDF ilegivel) para uma midia da fila: fecha a conversa no historico."""
    reply_text = _resume_prefix(note, reply_text)
    row.content, row.status = stored[:4000], "done"
    db.add(TelegramConversationMessage(user_id=user.id, role="assistant", content=reply_text[:4000],
                                       channel=row.channel))
    db.commit()
    return reply_text


def _media_row(db: Session, row: TelegramConversationMessage, key: str | None) -> ChatMedia | None:
    return db.scalar(select(ChatMedia).where(ChatMedia.message_id == row.id, ChatMedia.storage_key == key))


def resume_media(db: Session, user: User, request, row: TelegramConversationMessage, note: str) -> str | BotReply:
    """Reprocessa audio/foto/PDF guardados na fila: transcricao/leitura e depois o mesmo agente.

    ``MediaServiceDown``/``AIServiceDown`` sobem para a fila tentar de novo; nada e gravado em dobro porque a
    mensagem do usuario e a mesma linha (``row``) e as gravacoes financeiras continuam pedindo confirmacao.
    """
    from app.automation import telegram_bot
    try:
        data = read_bytes(request.media_key or "")
    except (FileNotFoundError, OSError):
        return _resume_local_reply(db, user, row, row.content, MSG_DOWNLOAD, note)
    media = _media_row(db, row, request.media_key)
    caption = request.caption or ""
    when = request.reference_date
    if request.kind == "audio":
        try:  # o app pode ja ter transcrito antes de a IA do agente cair
            transcript = media.transcript if media is not None and media.transcript else \
                transcribe_audio(db, data, request.media_name or "audio", request.media_mime)
        except MediaServiceDown:
            raise
        except MediaNotConfigured:
            return _resume_local_reply(db, user, row, row.content, MSG_AUDIO_OFF, note)
        except MediaProcessingError as exc:
            return _resume_local_reply(db, user, row, row.content,
                                       MSG_NOISE if "identificar fala" in str(exc) else MSG_AUDIO_FAIL, note)
        if looks_like_noise(transcript, None):
            return _resume_local_reply(db, user, row, row.content, MSG_NOISE, note)
        stored = f"\u00c1udio enviado. Transcri\u00e7\u00e3o: {transcript}"
        if media is not None:
            media.transcript = transcript
        reply = telegram_bot.agent_turn(db, user, transcript, when, stored_user_content=stored,
                                        user_message=row, resume_note=note)
        reply_text, keyboard = _split(reply)
        echo = f"\U0001f399\ufe0f Entendi: \u201c{_snippet(transcript)}\u201d"
        return BotReply(f"{echo}\n\n{reply_text}", keyboard)
    # Nesta versao so ha comprovante por imagem (PDF ainda nao e lido aqui).
    try:
        extracted = media.transcript.removeprefix(IMAGE_TRANSCRIPT_PREFIX) if media is not None and media.transcript \
            else describe_receipt(db, data, request.media_mime)
    except MediaServiceDown:
        raise
    except MediaNotConfigured:
        return _resume_local_reply(db, user, row, row.content, MSG_IMAGE_OFF, note)
    except MediaProcessingError:
        return _resume_local_reply(db, user, row, row.content, MSG_IMAGE_FAIL, note)
    from app.services.telegram_agent import receipt_prompt
    transcript = f"{IMAGE_TRANSCRIPT_PREFIX}{extracted}"
    stored = f"Comprovante enviado.\n{transcript}" + (f"\nLegenda: {caption}" if caption else "")
    if media is not None:
        media.transcript = transcript[:4000]
    reply = telegram_bot.agent_turn(db, user, receipt_prompt(extracted, caption)[:4000], when,
                                    stored_user_content=stored[:4000], user_message=row, resume_note=note)
    reply_text, keyboard = _split(reply)
    db.commit()
    return BotReply(reply_text, keyboard)


def speakable(text: str) -> str:
    """Texto do chat -> texto para fala: sem markdown/emoji e com valores em reais por extenso."""
    def money(match: re.Match) -> str:
        whole, cents = match.group(1).replace(".", ""), match.group(2)
        reais = f"{whole} {'real' if whole == '1' else 'reais'}"
        return reais if cents == "00" else f"{reais} e {int(cents)} {'centavo' if int(cents) == 1 else 'centavos'}"
    out = re.sub(r"R\$\s*(\d{1,3}(?:\.\d{3})+|\d+),(\d{2})", money, text)
    out = re.sub(r"[*_`#>]+", "", out)
    out = re.sub("[\U0001f000-\U0001faff\u2600-\u27bf\ufe0f]", "", out)
    return " ".join(out.split())


def deliver_voice(client, chat_id, reply, session_factory) -> bool:
    """Depois do texto: gera e envia a resposta falada de uma mensagem de voz. Nunca levanta erro."""
    text = getattr(reply, "voice_text", None)
    if not text:
        return False
    try:
        with session_factory() as db:
            if not (chat_media.setting(db, "audio_generation_model") or "").strip():
                return False
            with chat_action(client, chat_id, "record_voice"):
                generated = synthesize_speech(db, speakable(text))
            if not generated:
                return False
            audio, mime = generated
            client.send_voice(chat_id, audio, mime)
            if reply.message_id and reply.user_id:
                try:
                    db.add(ChatMedia(user_id=reply.user_id, message_id=reply.message_id, kind="audio_response",
                                     storage_key=store_bytes(audio, mime), filename="resposta.mp3", mime_type=mime,
                                     transcript=text, played_at=datetime.utcnow()))  # ja ouviu no Telegram: o app nao toca sozinho
                    db.commit()
                except Exception:
                    db.rollback()
                    logger.exception("telegram_voice_persist_failed user_id=%s", reply.user_id)
            return True
    except Exception as exc:  # so o tipo: mensagens de erro do httpx trazem a URL (e o token do bot)
        logger.warning("telegram_voice_reply_failed user_id=%s error=%s", getattr(reply, "user_id", None), type(exc).__name__)
        return False
