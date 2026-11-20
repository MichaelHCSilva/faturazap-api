#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\whatsapp_parser.py

"""Lê o formato de mensagens recebidas da API do WhatsApp (Meta) e devolve algo simples."""
from dataclasses import dataclass
from typing import Optional


@dataclass
class IncomingMessage:
    id: str
    phone: str                # número de quem enviou (só dígitos, com código do país)
    type: str                 # "text" | "image" | "document" | "interactive" | outro
    text: str = ""            # texto digitado
    button_id: str = ""       # id do botão ou item de lista tocado
    media_id: str = ""        # id do arquivo (foto/PDF) para baixar da Meta
    mime_type: str = ""
    filename: str = ""


def _parse_one(raw: dict) -> Optional[IncomingMessage]:
    message_id, phone, kind = raw.get("id"), raw.get("from"), raw.get("type")
    if not message_id or not phone or not kind:
        return None

    message = IncomingMessage(id=message_id, phone=phone, type=kind)
    if kind == "text":
        message.text = (raw.get("text") or {}).get("body", "")
    elif kind == "image":
        image = raw.get("image") or {}
        message.media_id, message.mime_type = image.get("id", ""), image.get("mime_type", "")
    elif kind == "document":
        document = raw.get("document") or {}
        message.media_id = document.get("id", "")
        message.mime_type = document.get("mime_type", "")
        message.filename = document.get("filename", "")
    elif kind == "interactive":
        interactive = raw.get("interactive") or {}
        reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
        message.button_id = reply.get("id", "")
    elif kind == "button":  # resposta rápida de um modelo de mensagem
        message.button_id = (raw.get("button") or {}).get("payload", "")
        message.type = "interactive"
    return message


def parse_messages(payload: dict) -> list[IncomingMessage]:
    """Extrai as mensagens de um webhook. Avisos de entrega/leitura (statuses) são ignorados."""
    messages = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for raw in (change.get("value") or {}).get("messages", []):
                parsed = _parse_one(raw)
                if parsed:
                    messages.append(parsed)
    return messages