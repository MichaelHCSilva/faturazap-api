#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\chat.py
"""Casos de uso de mensagens, independentes do canal (simulador web ou WhatsApp).

Cada função recebe a pessoa que está falando e devolve um `Reply` (texto, tabela e botões).
"""
import re
import unicodedata

from src.core import reporter
from src.services import conversation, ingestion
from src.services.conversation import Reply

_URL = re.compile(r"https?://\S+")

AI_BUSY_MESSAGE = "⏳ A IA está sobrecarregada agora. Tente de novo em alguns instantes."
IMAGE_FAILURE_MESSAGE = (
    "⚠️ Ops! Não consegui ler os dados dessa foto (talvez esteja apagada ou amassada). "
    "Tente outra foto mais nítida ou envie o link do QR Code."
)
PDF_FAILURE_MESSAGE = (
    "⚠️ Não consegui ler essa fatura. Verifique se o PDF não está protegido por senha ou corrompido."
)
# Mensagens do QR Code por motivo da falha (o link já ficou na fila, exceto dados inválidos).
QRCODE_FAILURE_MESSAGES = {
    "ai_unavailable": "⏳ A IA está sobrecarregada agora. Salvei o cupom na fila; use *Reprocessar fila* em instantes.",
    "sefaz": "⚠️ Não consegui acessar a página da SEFAZ. Salvei o cupom na fila; use *Reprocessar fila* mais tarde.",
    "invalid_data": "⚠️ Li o cupom, mas os dados vieram incompletos (sem itens ou sem total). Tente enviar a foto.",
    "unknown": "⚠️ Não consegui processar o cupom. Ele ficou na fila para tentar de novo.",
}


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower().strip()


def handle_text(person, text: str) -> Reply:
    """Texto digitado ou valor de um botão: link de QR Code, comandos de consulta ou conversa."""
    text = (text or "").strip()
    url = _URL.search(text)
    if url:
        return handle_url(person, url.group(0))

    command = _normalize(text)
    if command == "resumo":
        return Reply(reporter.get_financial_summary(person["id"]))
    if command == "lancamentos":
        return Reply(reporter.get_entries(person["id"]))
    return conversation.handle_message(person["id"], text)


def handle_url(person, url: str) -> Reply:
    result = ingestion.read_qrcode(url, person["id"])
    if result.status == "success":
        return conversation.add_document(person["id"], result.statement)
    if result.status == "duplicate":
        return Reply("ℹ️ Esse cupom já foi processado antes.", status="warning")
    message = QRCODE_FAILURE_MESSAGES.get(result.reason, QRCODE_FAILURE_MESSAGES["unknown"])
    return Reply(message, status="warning")


def handle_image(person, data: bytes, mime_type: str = "image/jpeg") -> Reply:
    result = ingestion.read_image(data, mime_type, owner_id=person["id"])
    if result.status == "success":
        return conversation.add_document(person["id"], result.statement)
    if result.status == "duplicate":
        return Reply("ℹ️ Esse cupom já foi processado antes.", status="warning")
    if result.reason == "ai_unavailable":
        return Reply(AI_BUSY_MESSAGE, status="warning")
    return Reply(IMAGE_FAILURE_MESSAGE, status="failed")


def handle_pdf(person, data: bytes) -> Reply:
    if not data or not data.startswith(b"%PDF"):
        return Reply("❌ Envie um arquivo PDF válido.", status="error")
    result = ingestion.read_pdf(data)
    if result.status == "success":
        return conversation.add_document(person["id"], result.statement)
    if result.status == "duplicate":
        return Reply("ℹ️ Essa fatura já foi processada antes.", status="warning")
    if result.reason == "ai_unavailable":
        return Reply(AI_BUSY_MESSAGE, status="warning")
    return Reply(PDF_FAILURE_MESSAGE, status="failed")