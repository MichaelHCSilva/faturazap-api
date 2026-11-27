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

AI_BUSY_MESSAGE = "⏳ O serviço de leitura está sobrecarregado no momento. Tente novamente em instantes."
IMAGE_FAILURE_MESSAGE = "⚠️ Não foi possível processar a imagem. Envie uma nova foto do QR Code do cupom."
PDF_FAILURE_MESSAGE = (
    "⚠️ Não foi possível ler essa fatura. Verifique se o PDF não está protegido por senha ou corrompido."
)

# Orientação por motivo da falha na foto (medido pelo código, sem IA).
IMAGE_GUIDANCE = {
    "dark": "⚠️ A imagem está escura. Fotografe em um local mais iluminado, sem sombra sobre o cupom.",
    "blurry": "⚠️ A imagem está desfocada. Mantenha o aparelho firme, aguarde o foco e envie novamente.",
    "qr_small": "⚠️ O QR Code está pequeno na imagem. Aproxime a câmera e enquadre apenas o QR Code.",
    "qr_unreadable": (
        "⚠️ O QR Code foi localizado, mas não pôde ser lido. "
        "Envie uma foto mais nítida, sem reflexo, enquadrando apenas o QR Code."
    ),
    "no_qr": "⚠️ Não foi possível localizar o QR Code. Fotografe a parte do cupom onde ele aparece, com o QR Code inteiro à vista.",
    "key_only": (
        "⚠️ A chave de acesso foi identificada, mas é necessário o QR Code para obter os dados da nota. "
        "Envie uma foto dele."
    ),
}
ALTERNATIVE_MESSAGE = (
    "\n\nAlternativas: envie a imagem como *Documento* (📎 → Documento), para evitar a compressão do WhatsApp, "
    "ou escaneie o QR Code com a câmera do celular e envie o link aqui."
)
FAILURES_BEFORE_ALTERNATIVE = 2

# Mensagens do QR Code por motivo da falha (o link já ficou na fila, exceto dados inválidos).
QRCODE_FAILURE_MESSAGES = {
    "ai_unavailable": "⏳ O serviço de leitura está sobrecarregado. O cupom foi salvo na fila; use *Reprocessar fila* em instantes.",
    "invalid_data": "⚠️ O cupom foi lido, mas os dados vieram incompletos (sem itens ou sem total). Envie uma nova foto do QR Code.",
    "unknown": "⚠️ Não foi possível processar o cupom. Ele foi salvo na fila para nova tentativa.",
}

# Falhas seguidas de foto por pessoa (em memória; zera ao reiniciar o servidor, o que não causa problema).
_photo_failures: dict[int, int] = {}


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower().strip()


def handle_text(person, text: str) -> Reply:
    """Texto digitado ou valor de um botão: link de QR Code, chave de acesso, comandos ou conversa."""
    text = (text or "").strip()
    url = _URL.search(text)
    if url:
        return handle_url(person, url.group(0))

    if not re.search(r"[A-Za-zÀ-ÿ]", text) and len(re.sub(r"\D", "", text)) == 44:
        return handle_key(person, text)

    command = _normalize(text)
    if command == "resumo":
        return Reply(reporter.get_financial_summary(person["id"]))
    if command == "lancamentos":
        return Reply(reporter.get_entries(person["id"]))
    return conversation.handle_message(person["id"], text)


def handle_url(person, url: str) -> Reply:
    result = ingestion.read_qrcode(url, person["id"])
    if result.status == "success":
        _photo_failures.pop(person["id"], None)
        return conversation.add_document(person["id"], result.statement)
    if result.status == "duplicate":
        return Reply("ℹ️ Esse cupom já foi processado anteriormente.", status="warning")
    message = QRCODE_FAILURE_MESSAGES.get(result.reason, QRCODE_FAILURE_MESSAGES["unknown"])
    return Reply(message, status="warning")


def handle_key(person, text: str) -> Reply:
    """Chave de acesso digitada: não abre a nota, só detecta duplicado e pede o QR Code."""
    result = ingestion.read_access_key(text, person["id"])
    if result.status == "duplicate":
        return Reply("ℹ️ Esse cupom já foi processado anteriormente.", status="warning")
    message = IMAGE_GUIDANCE["key_only"] if result.reason == "key_only" else f"⚠️ {result.error}"
    return Reply(message, status="warning")


def handle_image(person, data: bytes, mime_type: str = "image/jpeg") -> Reply:
    person_id = person["id"]
    result = ingestion.read_image(data, mime_type, owner_id=person_id)
    if result.status == "success":
        _photo_failures.pop(person_id, None)
        return conversation.add_document(person_id, result.statement)
    if result.status == "duplicate":
        _photo_failures.pop(person_id, None)
        return Reply("ℹ️ Esse cupom já foi processado anteriormente.", status="warning")
    if result.reason == "ai_unavailable":
        return Reply(AI_BUSY_MESSAGE, status="warning")

    if result.reason == "pos_unclear":
        message = f"⚠️ {result.error}"
    elif result.reason in IMAGE_GUIDANCE:
        message = IMAGE_GUIDANCE[result.reason]
    else:  # a foto trouxe um QR Code, mas a leitura da nota falhou
        return Reply(QRCODE_FAILURE_MESSAGES.get(result.reason, IMAGE_FAILURE_MESSAGE), status="failed")

    failures = _photo_failures.get(person_id, 0) + 1
    _photo_failures[person_id] = failures
    if failures >= FAILURES_BEFORE_ALTERNATIVE:
        message += ALTERNATIVE_MESSAGE
    return Reply(message, status="failed")


def handle_pdf(person, data: bytes) -> Reply:
    if not data or not data.startswith(b"%PDF"):
        return Reply("❌ Envie um arquivo PDF válido.", status="error")
    result = ingestion.read_pdf(data)
    if result.status == "success":
        return conversation.add_document(person["id"], result.statement)
    if result.status == "duplicate":
        return Reply("ℹ️ Essa fatura já foi processada anteriormente.", status="warning")
    if result.reason == "ai_unavailable":
        return Reply(AI_BUSY_MESSAGE, status="warning")
    return Reply(PDF_FAILURE_MESSAGE, status="failed")