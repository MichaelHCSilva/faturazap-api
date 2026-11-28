#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\whatsapp_format.py

"""Converte a resposta da conversa (texto, tabela, botões) para mensagens do WhatsApp.

Limites do WhatsApp que moldam o formato:
  - texto: 4096 caracteres;
  - mensagem interativa: corpo de 1024 caracteres (obrigatório, não pode ser vazio);
  - botões: no máximo 3, com título de até 20 caracteres;
  - lista: no máximo 10 itens, com título de até 24 caracteres.

A tabela vira um "cupom" em fonte monoespaçada (bloco ```), uma linha por item:

        IRMAOS MUFFATO E CIA LTDA
    ----------------------------------------
    ITEM             QTD  UNIT.  VALOR RESP.
    01 PAO WICKBOLD  1un  14,09  14,09   M
    ----------------------------------------
    TOTAL A PAGAR:              R$ 114,05

O nome da loja vem em table["title"]. As colunas são localizadas pelo nome. Qtd e Unit. só aparecem
se o documento traz esses dados. Na tabela final, as colunas depois de "Responsável" são as pessoas:
delas saem as iniciais e o "RESUMO POR RESPONSÁVEL".

Resposta com tabela: o cupom e o botão de opções. Se houver texto (aviso), ele vai no corpo do botão.
"""
import logging
import unicodedata
from dataclasses import dataclass

from src.services.conversation import Chip, Reply

logger = logging.getLogger(__name__)

MAX_TEXT = 4000
MAX_BODY = 1000
MAX_BUTTONS = 3
MAX_LIST_ROWS = 10
BUTTON_TITLE = 20
ROW_TITLE = 24

# Corpo mínimo da mensagem de opções (a API do WhatsApp não aceita corpo vazio).
OPTIONS_BODY = "Escolha uma opção:"

# Largura do cupom em caracteres. Se quebrar linha no seu celular, diminua TABLE_WIDTH.
TABLE_WIDTH = 40
DESC_MIN = 10
QTY_W, UNIT_W, VALUE_W, RESP_W = 8, 6, 7, 5
NUMBER_W = 3  # "01 "

_SPLIT_PREFIX = "Dividido: "
_QTY_COLS = ("Qtd",)
_UNIT_COLS = ("Unit.", "Vl. unit.")


@dataclass
class Layout:
    has_qty: bool
    has_unit: bool
    has_resp: bool
    label_w: int
    width: int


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


def _norm(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).upper().strip()


def _initials(names: list[str]) -> dict[str, str]:
    """Iniciais únicas por nome: "M", "A"... Se duas começam igual, usa mais letras ("An", "Al")."""
    keys = {name: (_norm(name) or "?") for name in names}
    result = {}
    for name, key in keys.items():
        size = 1
        while size < len(key) and any(o != name and keys[o].startswith(key[:size]) for o in keys):
            size += 1
        result[name] = key[:1] + key[1:size].lower()
    return result


def _cell(columns: list[str], row: list[str], *names: str) -> str:
    """Conteúdo da primeira coluna existente entre `names`, ou vazio."""
    for name in names:
        if name in columns:
            return row[columns.index(name)]
    return ""


def _money(text: str) -> str:
    """Tira o "R$" da célula: nas linhas do cupom o valor vai sem o símbolo."""
    return (text or "").replace("R$", "").strip()


def _to_float(text: str) -> float:
    cleaned = _money(text).replace(".", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _fmt(value: float) -> str:
    return f"{value:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _pair(left: str, right: str, width: int) -> str:
    """Texto à esquerda e valor colado na direita do cupom."""
    return f"{left}{right:>{max(width - len(left), len(right))}}"


def _layout(columns: list[str]) -> Layout:
    has_qty = any(c in columns for c in _QTY_COLS)
    has_unit = any(c in columns for c in _UNIT_COLS)
    has_resp = "Responsável" in columns
    others = 1 + VALUE_W
    others += (1 + QTY_W) if has_qty else 0
    others += (1 + UNIT_W) if has_unit else 0
    others += (1 + RESP_W) if has_resp else 0
    desc = max(DESC_MIN, TABLE_WIDTH - NUMBER_W - others)
    label_w = NUMBER_W + desc
    return Layout(has_qty, has_unit, has_resp, label_w, label_w + others)


def _row(lay: Layout, label: str, qty: str = "", unit: str = "", value: str = "", resp: str = "") -> str:
    line = label[: lay.label_w].ljust(lay.label_w)
    if lay.has_qty:
        line += f" {qty:>{QTY_W}}"
    if lay.has_unit:
        line += f" {unit:>{UNIT_W}}"
    line += f" {value:>{VALUE_W}}"
    if lay.has_resp:
        line += f" {resp:^{RESP_W}}"
    return line.rstrip()


def _who(cell: str, initials: dict[str, str]) -> str:
    """"Ana" -> "A"; "Dividido: Ana, Michael" -> "A + M"."""
    if not cell:
        return ""
    names = cell[len(_SPLIT_PREFIX):].split(", ") if cell.startswith(_SPLIT_PREFIX) else [cell]
    return " + ".join(initials.get(name, name[:1].upper()) for name in names)


def table_to_text(table: dict) -> list[str]:
    """Cupom em blocos monoespaçados (mais de um bloco só se passar do limite do WhatsApp)."""
    columns = table["columns"]
    lay = _layout(columns)
    people_start = columns.index("Responsável") + 1 if lay.has_resp else len(columns)
    people = columns[people_start:]
    initials = _initials(people)
    sep = "-" * lay.width

    lines = []
    title = table.get("title") or ""
    if title:
        lines.append(title.upper()[: lay.width].center(lay.width).rstrip())
    lines += [sep, _row(lay, "ITEM", "QTD", "UNIT.", "VALOR", "RESP.")]

    for row in table["rows"]:
        number = _cell(columns, row, "#")
        item = _cell(columns, row, "Item")
        label = f"{number.zfill(2)} {item}" if number else item
        lines.append(
            _row(
                lay,
                label,
                _cell(columns, row, *_QTY_COLS).replace(" ", "").lower(),
                _money(_cell(columns, row, *_UNIT_COLS)),
                _money(_cell(columns, row, "Valor")),
                _who(_cell(columns, row, "Responsável"), initials),
            )
        )
    lines.append(sep)

    footer = table.get("footer")
    if footer:
        total = _to_float(_cell(columns, footer, "Valor"))
        discount = round(sum(_to_float(_cell(columns, r, "Desc.")) for r in table["rows"]), 2)
        if discount > 0:
            lines.append(_pair("TOTAL DOS PRODUTOS", f"R$ {_fmt(total + discount)}", lay.width))
            lines.append(_pair("DESCONTO", f"R$ {_fmt(discount)}", lay.width))
        lines.append(_pair("TOTAL A PAGAR:", f"R$ {_fmt(total)}", lay.width))

        if people:
            lines += [sep, "RESUMO POR RESPONSÁVEL:"]
            for offset, name in enumerate(people):
                value = _money(footer[people_start + offset])
                lines.append(_pair(f"{initials[name]} - {name}", f"R$ {value}", lay.width))

    return [f"```{part}```" for part in _chunk("\n".join(lines), MAX_TEXT - 10)]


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
    """Lista de mensagens a enviar: o cupom (se houver tabela) e o texto/botões."""
    payloads: list[dict] = []
    if reply.table:
        payloads += [_text(part) for part in table_to_text(reply.table)]

    text = reply.text.strip()
    if reply.chips:
        body = text or OPTIONS_BODY
        if len(body) <= MAX_BODY:
            payloads.append(_interactive(body, reply.chips))
        else:
            payloads += [_text(part) for part in _chunk(text)]
            payloads.append(_interactive(OPTIONS_BODY, reply.chips))
    elif text:
        payloads += [_text(part) for part in _chunk(text)]

    return payloads