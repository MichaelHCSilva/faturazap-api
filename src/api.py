#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\api.py
"""API Flask do FaturaZap (Modo Produção - WhatsApp Oficial da Meta)."""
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

UNKNOWN_NUMBER_MESSAGE = (
    "Não reconheci este número. Peça a quem administra o FaturaZap para cadastrá-lo."
)
GENERIC_ERROR_MESSAGE = "❌ Tive um problema ao processar sua mensagem. Tente de novo em instantes."
READING_MESSAGE = "🔎 Lendo o documento, só um instante..."
UNSUPPORTED_MESSAGE = "Não entendi esse tipo de mensagem. Envie um texto, uma foto de cupom ou um PDF."

# A Meta exige resposta em poucos segundos e reenvia se demorarmos; a leitura por IA demora mais.
# Por isso respondemos 200 na hora e processamos em segundo plano.
_executor = ThreadPoolExecutor(max_workers=4)
_phone_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
_locks_guard = threading.Lock()


# --- Helpers de Proteção e Requisição --------------------------------------------------

def _reply(status: str, message: str, http_status: int = 200):
    return jsonify({"status": status, "response_message": message}), http_status


def _admin_allowed() -> bool:
    if config.ADMIN_TOKEN:
        sent = request.headers.get("X-Admin-Token", "")
        return hmac.compare_digest(sent, config.ADMIN_TOKEN)
    return True  # Sem token configurado no ambiente, permite acesso local


def admin_only(view):
    """Rotas de administração: exigem o cabeçalho X-Admin-Token."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not _admin_allowed():
            return _reply("error", "Acesso negado.", 403)
        return view(*args, **kwargs)
    return wrapper


def _field(name: str):
    """Lê um campo de form-data, da query string ou de JSON."""
    value = request.form.get(name)
    if value is None:
        value = request.args.get(name)
    if value is None:
        payload = request.get_json(silent=True)
        if isinstance(payload, dict):
            value = payload.get(name)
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


# --- WhatsApp oficial (Meta) -------------------------------------------------------------

def _replies_for(person, message: IncomingMessage) -> list[Reply]:
    """Decide o que fazer com a mensagem e devolve as respostas."""
    phone = message.phone

    if message.type == "text":
        text = message.text
        if "http" in text.lower():
            whatsapp_client.send_text(phone, READING_MESSAGE)
        return [chat.handle_text(person, text)]

    if message.type == "interactive":
        return [chat.handle_text(person, message.button_id)]

    if message.type == "image":
        whatsapp_client.send_text(phone, READING_MESSAGE)
        data, mime = whatsapp_client.download_media(message.media_id)
        return [chat.handle_image(person, data, mime if mime.startswith("image/") else "image/jpeg")]

    if message.type == "document":
        if message.mime_type != "application/pdf":
            return [Reply("Só consigo ler documentos em PDF.", status="warning")]
        whatsapp_client.send_text(phone, READING_MESSAGE)
        data, _ = whatsapp_client.download_media(message.media_id)
        return [chat.handle_pdf(person, data)]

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
                logger.exception("Também não consegui avisar o usuário do erro")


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
    raw_body = request.get_data()
    if not _valid_signature(raw_body, request.headers.get("X-Hub-Signature-256")):
        return "Forbidden", 403

    payload = request.get_json(silent=True) or {}
    for message in parse_messages(payload):
        if repository.mark_message_processed(message.id):  # ignora reenvios da Meta
            _executor.submit(_process_incoming, message)
    return "", 200


# --- Administração -------------------------------------------------------------------------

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
        return _reply("error", "❌ Telefone inválido. Use DDD + número (ex.: 41 99999-9999).", 400)
    except repository.DuplicatePersonError:
        return _reply("error", "❌ Já existe uma pessoa com esse nome ou telefone.", 409)
    return jsonify({"id": person_id, "name": name, "phone": repository.get_person(person_id)["phone"]}), 201


@app.patch("/people/<int:person_id>")
@admin_only
def update_person(person_id: int):
    """Troca o telefone ou desativa/reativa uma pessoa, mantendo todo o histórico dela."""
    payload = request.get_json(silent=True) or {}
    phone = payload.get("phone")
    active = payload.get("active")
    try:
        found = repository.update_person(person_id, phone=phone, active=active)
    except ValueError:
        return _reply("error", "❌ Telefone inválido. Use DDD + número (ex.: 41 99999-9999).", 400)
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