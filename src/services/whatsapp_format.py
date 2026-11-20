#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\whatsapp_format.py

"""Converte a resposta da conversa (texto, tabela, botões) para mensagens do WhatsApp.

Limites do WhatsApp que moldam o formato:
  - texto: 4096 caracteres;
  - mensagem interativa: corpo de 1024 caracteres;
  - botões: no máximo 3, com título de até 20 caracteres;
  - lista: no máximo 10 itens, com título de até 24 caracteres.
Tabelas não existem no WhatsApp: viram linhas de texto.
"""
import logging

from src.services.conversation import Chip, Reply

logger = logging.getLogger(__name__)

MAX_TEXT = 4000
MAX_BODY = 1000
MAX_BUTTONS = 3
MAX_LIST_ROWS = 10
BUTTON_TITLE = 20
ROW_TITLE = 24


def _clip(text: str, size: int) -> str:
    return text if len(text) <= size else text[: size - 1] + "…"


def _chunk(text: str, size: int = MAX_TEXT) -> list[str]:
    """Divide um texto longo em partes, quebrando nas linhas."""
    parts, current = [], ""
    for line in text.split("\n"):
        if current and len(current) + len(line) + 1 > size:
            parts.append(current)
            current = ""
        current += ("\n" if current else "") + line[:size]
    if current:
        parts.append(current)
    return parts or [""]


def _extras(columns: list[str], row: list[str]) -> list[str]:
    """Colunas além de #, item e valor (responsável e parte de cada pessoa)."""
    extras = []
    for index in range(3, len(columns)):
        if not row[index]:
            continue
        extras.append(row[index] if columns[index] == "Responsável" else f"{columns[index]} {row[index]}")
    return extras


def table_to_text(table: dict) -> str:
    columns = table["columns"]
    lines = []
    for row in table["rows"]:
        lines.append(f"{row[0]}. {row[1]} — {row[2]}")
        extras = _extras(columns, row)
        if extras:
            lines.append("   " + " · ".join(extras))
    footer = table.get("footer")
    if footer:
        extras = _extras(columns, footer)
        lines.append(f"*{footer[1]}:* {footer[2]}" + (" · " + " · ".join(extras) if extras else ""))
    return "\n".join(lines)


def _text(body: str) -> dict:
    return {"type": "text", "text": {"body": body}}


def _interactive(body: str, chips: list[Chip]) -> dict:
    if len(chips) <= MAX_BUTTONS:
        buttons = [
            {"type": "reply", "reply": {"id": chip.value[:256], "title": _clip(chip.label, BUTTON_TITLE)}}
            for chip in chips
        ]
        return {
            "type": "interactive",
            "interactive": {"type": "button", "body": {"text": body}, "action": {"buttons": buttons}},
        }

    if len(chips) > MAX_LIST_ROWS:
        logger.warning("Resposta com %d opções; o WhatsApp aceita %d. Excedentes descartadas.",
                       len(chips), MAX_LIST_ROWS)
    rows = [
        {"id": chip.value[:200], "title": _clip(chip.label, ROW_TITLE)} for chip in chips[:MAX_LIST_ROWS]
    ]
    return {
        "type": "interactive",
        "interactive": {
            "type": "list",
            "body": {"text": body},
            "action": {"button": "Opções", "sections": [{"title": "Opções", "rows": rows}]},
        },
    }


def to_payloads(reply: Reply) -> list[dict]:
    """Lista de mensagens a enviar (texto e/ou interativa) para representar a resposta."""
    text = reply.text
    if reply.table:
        text += "\n\n" + table_to_text(reply.table)

    if not reply.chips:
        return [_text(part) for part in _chunk(text)]

    # Tabela ou texto longo vão numa mensagem de texto; a interativa só leva a pergunta curta.
    if reply.table or len(text) > MAX_BODY:
        payloads = [_text(part) for part in _chunk(text)]
        body = "Escolha uma opção:"
    else:
        payloads, body = [], text
    payloads.append(_interactive(body, reply.chips))
    return payloads