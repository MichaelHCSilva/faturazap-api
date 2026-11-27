#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\api.py
"""API Flask do FaturaZap (WhatsApp oficial da Meta)."""
import hashlib
import hmac
import logging
import os
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import wraps

from flask import Flask, jsonify, request

from src import config
from src.core import repository
from src.core.database import init_db
from src.services import chat, conversation, ingestion, whatsapp_client
from src.services.conversation import Reply
from src.services.whatsapp_parser import IncomingMessage, parse_messages

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = config.MAX_UPLOAD_BYTES

init_db()

UNKNOWN_NUMBER_MESSAGE = "Este número não está cadastrado. Solicite o cadastro a quem administra o FaturaZap."
GENERIC_ERROR_MESSAGE = "❌ Ocorreu um erro ao processar sua mensagem. Tente novamente em instantes."
READING_MESSAGE = "🔎 Lendo o documento, aguarde um instante..."
UNSUPPORTED_MESSAGE = "Tipo de mensagem não suportado. Envie um texto, a foto do QR Code de um cupom ou uma fatura em PDF."
UNSUPPORTED_DOCUMENT_MESSAGE = "Formato de arquivo não suportado. Envie uma fatura em PDF ou a imagem do QR Code do cupom."
INVALID_PHONE_MESSAGE = "❌ Telefone inválido. Use DDD + número (ex.: 41 99999-9999)."

# A Meta exige resposta em poucos segundos e reenvia se demorarmos; a leitura por IA demora mais.
# Por isso respondemos 200 na hora e processamos em segundo plano.
_executor = ThreadPoolExecutor(max_workers=4)
_phone_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
_locks_guard = threading.Lock()


# --- Helpers -----------------------------------------------------------------------

def _reply(status: str, message: str, http_status: int = 200):
    return jsonify({"status": status, "response_message": message}), http_status


def admin_only(view):
    """Rotas de administração: exigem o cabeçalho X-Admin-Token (bloqueadas se ADMIN_TOKEN não existir)."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        sent = request.headers.get("X-Admin-Token", "")
        if not config.ADMIN_TOKEN or not hmac.compare_digest(sent, config.ADMIN_TOKEN):
            return _reply("error", "Acesso negado.", 403)
        return view(*args, **kwargs)
    return wrapper


def _field(name: str):
    """Lê um campo de form-data, da query string ou de JSON."""
    value = request.form.get(name) or request.args.get(name)
    if value is None:
        payload = request.get_json(silent=True)
        value = payload.get(name) if isinstance(payload, dict) else None
    return value


def _valid_signature(raw_body: bytes, header: str | None) -> bool:
    """Confere a assinatura da Meta: impede que alguém forje mensagens de outra pessoa."""
    if not config.WHATSAPP_APP_SECRET or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(config.WHATSAPP_APP_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def _phone_lock(phone: str) -> threading.Lock:
    with _locks_guard:
        return _phone_locks[phone]


# --- WhatsApp oficial (Meta) -------------------------------------------------------

def _image_reply(person, message: IncomingMessage) -> Reply:
    """Foto ou imagem enviada como documento (sem compressão do WhatsApp): lê o QR Code do cupom."""
    whatsapp_client.send_text(message.phone, READING_MESSAGE)
    data, mime = whatsapp_client.download_media(message.media_id)
    return chat.handle_image(person, data, mime if mime.startswith("image/") else "image/jpeg")


def _replies_for(person, message: IncomingMessage) -> list[Reply]:
    """Decide o que fazer com a mensagem e devolve as respostas."""
    phone = message.phone

    if message.type == "text":
        if "http" in message.text.lower():
            whatsapp_client.send_text(phone, READING_MESSAGE)
        return [chat.handle_text(person, message.text)]

    if message.type == "interactive":
        return [chat.handle_text(person, message.button_id)]

    if message.type == "image":
        return [_image_reply(person, message)]

    if message.type == "document":
        if message.mime_type == "application/pdf":
            whatsapp_client.send_text(phone, READING_MESSAGE)
            data, _ = whatsapp_client.download_media(message.media_id)
            return [chat.handle_pdf(person, data)]
        if message.mime_type.startswith("image/"):
            return [_image_reply(person, message)]
        return [Reply(UNSUPPORTED_DOCUMENT_MESSAGE, status="warning")]

    return [Reply(UNSUPPORTED_MESSAGE, status="warning")]


def _process_incoming(message: IncomingMessage) -> None:
    """Trata uma mensagem recebida (roda em segundo plano)."""
    with _phone_lock(message.phone):  # mensagens da mesma pessoa são tratadas em ordem
        try:
            person = repository.get_person_by_phone(message.phone)
            if person is None or not person["active"]:
                whatsapp_client.send_text(message.phone, UNKNOWN_NUMBER_MESSAGE)
                return
            for reply in _replies_for(person, message):
                whatsapp_client.send_reply(message.phone, reply)
        except Exception:
            logger.exception("Erro ao tratar a mensagem %s", message.id)
            try:
                whatsapp_client.send_text(message.phone, GENERIC_ERROR_MESSAGE)
            except Exception:
                logger.exception("Também não foi possível avisar o usuário do erro")


@app.get("/webhook/meta")
def meta_verify():
    """A Meta chama este endereço uma vez, ao cadastrar o webhook, para confirmar que é nosso."""
    token_ok = config.WHATSAPP_VERIFY_TOKEN and hmac.compare_digest(
        request.args.get("hub.verify_token", ""), config.WHATSAPP_VERIFY_TOKEN
    )
    if request.args.get("hub.mode") == "subscribe" and token_ok:
        return request.args.get("hub.challenge", ""), 200
    return "Forbidden", 403


@app.post("/webhook/meta")
def meta_receive():
    if not _valid_signature(request.get_data(), request.headers.get("X-Hub-Signature-256")):
        return "Forbidden", 403

    for message in parse_messages(request.get_json(silent=True) or {}):
        if repository.mark_message_processed(message.id):  # ignora reenvios da Meta
            _executor.submit(_process_incoming, message)
    return "", 200


# --- Administração -----------------------------------------------------------------

@app.get("/people")
@admin_only
def list_people():
    return jsonify([dict(row) for row in repository.list_people()])


@app.post("/people")
@admin_only
def create_person():
    name = (_field("name") or "").strip()
    phone = (_field("phone") or "").strip() or None
    if not name:
        return _reply("error", "❌ Informe o nome da pessoa.", 400)
    try:
        person_id = repository.create_person(name, phone)
    except ValueError:
        return _reply("error", INVALID_PHONE_MESSAGE, 400)
    except repository.DuplicatePersonError:
        return _reply("error", "❌ Já existe uma pessoa com esse nome ou telefone.", 409)
    return jsonify(dict(repository.get_person(person_id))), 201


@app.patch("/people/<int:person_id>")
@admin_only
def update_person(person_id: int):
    """Troca o telefone ou desativa/reativa uma pessoa, mantendo todo o histórico dela."""
    payload = request.get_json(silent=True) or {}
    active = payload.get("active")
    if active is not None and not isinstance(active, bool):
        return _reply("error", "❌ O campo 'active' deve ser true ou false.", 400)
    try:
        found = repository.update_person(person_id, phone=payload.get("phone"), active=active)
    except ValueError:
        return _reply("error", INVALID_PHONE_MESSAGE, 400)
    except repository.DuplicatePersonError:
        return _reply("error", "❌ Já existe uma pessoa com esse telefone.", 409)
    if not found:
        return _reply("error", "❌ Pessoa não encontrada.", 404)
    return jsonify(dict(repository.get_person(person_id)))


@app.post("/webhook/reprocess")
@admin_only
def reprocess_failed():
    """Reprocessa os links da fila. Cada dono vê o documento ao digitar 'continuar'."""
    counts, ready = ingestion.reprocess_failed_qrcodes()
    for owner_id, statement in ready:
        conversation.add_document(owner_id, statement)
    message = (
        f"🔄 Reprocessamento: {counts['success']} lido(s), {counts['duplicate']} duplicado(s), "
        f"{counts['failed']} ainda com falha, {counts['skipped']} sem dono."
    )
    if counts["success"]:
        message += "\nQuem enviou os cupons deve digitar *continuar* para ver e confirmar."
    return _reply("success", message)


@app.errorhandler(413)
def file_too_large(_error):
    return _reply("error", "❌ Arquivo grande demais.", 413)


if __name__ == "__main__":
    app.run(
        host=os.getenv("FLASK_HOST", "127.0.0.1"),
        port=int(os.getenv("FLASK_PORT", "5000")),
        debug=os.getenv("FLASK_DEBUG") == "1",
    )