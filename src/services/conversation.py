#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\conversation.py
"""Conversa guiada: mostra o documento lido, a IA divide os itens pela frase do usuário e só grava após confirmação.

Fluxo (o estado fica no rascunho, no banco):
    REVIEW  -> documento lido: o usuário escreve a divisão (IA) ou usa "Tudo meu" / "Dividir itens"
    ITEM    -> plano B manual: um item por vez, marcando quem participou
    CONFIRM -> tabela final com o responsável de cada item: "Gravar", "Corrigir" ou escrever o ajuste
    gravado -> só aqui os dados vão para o banco

Comandos de botão chegam curtos ("mode:split", "toggle:2", "next", "save"); qualquer outro texto
é interpretado pela IA como instrução de divisão.
"""
import logging
import unicodedata
from dataclasses import dataclass, field
from typing import Optional

from src.core import repository
from src.core.formatting import format_brl, format_cents
from src.core.repository import DuplicateStatementError, NewItem, NewStatement
from src.core.splitting import build_shares
from src.services import drafts, gemini_service
from src.services.drafts import CONFIRM, ITEM, PICK_ITEM, REVIEW, Draft
from src.services.gemini_service import GeminiError

logger = logging.getLogger(__name__)

HELP_TEXT = (
    "Não há nada em andamento. Envie um cupom (link ou foto do QR Code) ou uma fatura em PDF. "
    "Para ver seus gastos, use *Resumo* ou *Lançamentos*."
)
SPLIT_HINT = "\n\n💬 Escreva quem dividiu (ex.: _dividi com a Ana, só o leite foi meu_) ou use os botões."
AI_FAIL_NOTE = "⏳ A IA não respondeu agora. Tente escrever de novo ou use os botões."
AI_UNCLEAR_NOTE = "Não consegui montar a divisão. Escreva de outro jeito (ex.: _dividi tudo com a Ana_)."
# Diferença (R$) entre a soma dos itens e o total a partir da qual o usuário é avisado.
TOTAL_WARN_DIFF = 0.10
# Com mais itens que isto, a lista de "corrigir item" não cabe em botões: a pessoa digita o número.
MAX_PICK_BUTTONS = 8
_RESUME = {"continuar", "pendencias", "pendências"}
_CANCEL = {"cancel", "cancelar"}


@dataclass
class Chip:
    label: str
    value: str


@dataclass
class Reply:
    text: str
    table: Optional[dict] = None
    chips: list[Chip] = field(default_factory=list)
    status: str = "success"  # "success" | "warning" | "failed" | "error"


def help_reply() -> Reply:
    return Reply(HELP_TEXT, None, [Chip("📊 Resumo", "resumo"), Chip("🧾 Lançamentos", "lancamentos")])


# --- Helpers -----------------------------------------------------------------------

def _people(active_only: bool = False) -> dict[int, str]:
    return {row["id"]: row["name"] for row in repository.list_people(active_only)}


def _norm(text: str) -> str:
    """Minúsculas e sem acento, para casar nomes devolvidos pela IA."""
    decomposed = unicodedata.normalize("NFD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower().strip()


def _origin(statement: NewStatement) -> str:
    return statement.store_name or statement.card_name


def _qty_text(item: NewItem) -> str:
    """Quantidade com a unidade: "2 UN", "0,250 KG". Vazio se o documento não traz quantidade."""
    if item.quantity is None:
        return ""
    quantity = float(item.quantity)
    text = f"{quantity:g}" if quantity.is_integer() else f"{quantity:.3f}".replace(".", ",")
    return f"{text} {item.unit}" if item.unit else text


def _items_table(statement: NewStatement) -> dict:
    """Lista dos itens lidos. Qtd, valor unitário e desconto só aparecem quando o documento traz esses dados."""
    items = statement.items
    has_qty = any(i.quantity is not None or i.unit_price is not None for i in items)
    has_discount = any((i.discount or 0.0) > 0 for i in items)

    columns = ["#", "Item"]
    if has_qty:
        columns += ["Qtd", "Vl. unit."]
    if has_discount:
        columns.append("Desc.")
    columns.append("Valor")

    rows = []
    for index, item in enumerate(items):
        row = [str(index + 1), item.description]
        if has_qty:
            row += [_qty_text(item), format_brl(item.unit_price) if item.unit_price is not None else ""]
        if has_discount:
            row.append(format_brl(item.discount) if (item.discount or 0.0) > 0 else "")
        row.append(format_brl(item.net_amount))
        rows.append(row)

    footer = ["", "Total"] + [""] * (len(columns) - 3) + [format_brl(statement.total_amount)]
    return {"columns": columns, "rows": rows, "footer": footer}


def _total_note(statement: NewStatement) -> str:
    """Aviso quando a soma dos itens não bate com o total do cupom. Nunca bloqueia: a lista sempre aparece."""
    items_sum = round(sum(item.net_amount for item in statement.items), 2)
    diff = round(abs(items_sum - statement.total_amount), 2)
    if diff <= TOTAL_WARN_DIFF:
        return ""
    logger.warning(
        "Divergência soma/total: items_count=%d items_sum=%.2f total_amount=%.2f diff=%.2f",
        len(statement.items),
        items_sum,
        statement.total_amount,
        diff,
    )
    return (
        f"⚠️ A soma dos itens ({format_brl(items_sum)}) difere do total do cupom "
        f"({format_brl(statement.total_amount)}) em {format_brl(diff)}. Confira a lista.\n\n"
    )


def _final_table(draft: Draft, owner_id: int) -> tuple[dict, list[tuple[int, int, int]]]:
    """Tabela final com o responsável de cada item e a parte de cada pessoa."""
    statement = draft.statement
    people = _people()
    shares = build_shares([i.net_amount for i in statement.items], draft.assignments, owner_id)

    involved = sorted({person_id for _, person_id, _ in shares})
    by_item: dict[int, dict[int, int]] = {}
    for index, person_id, cents in shares:
        by_item.setdefault(index, {})[person_id] = cents

    rows = []
    for index, item in enumerate(statement.items):
        parts = by_item.get(index, {})
        names = [people.get(pid, f"#{pid}") for pid in sorted(parts)]
        who = names[0] if len(names) == 1 else "Dividido: " + ", ".join(names)
        rows.append(
            [str(index + 1), item.description, format_brl(item.net_amount), who]
            + [format_cents(parts[pid]) if pid in parts else "" for pid in involved]
        )

    totals = {pid: sum(c for _, p, c in shares if p == pid) for pid in involved}
    table = {
        "columns": ["#", "Item", "Valor", "Responsável"] + [people.get(pid, f"#{pid}") for pid in involved],
        "rows": rows,
        "footer": ["", "Total", format_brl(statement.total_amount), ""]
        + [format_cents(totals[pid]) for pid in involved],
    }
    return table, shares


# --- Perguntas (o que o bot mostra em cada estado) -------------------------------------

def _review_prompt(owner_id: int, draft: Draft) -> Reply:
    statement = draft.statement
    owner = repository.get_person(owner_id)
    return Reply(
        f"{_total_note(statement)}{owner['name']}, li *{_origin(statement)}* ({statement.due_date}): "
        f"{format_brl(statement.total_amount)}. Confere se está certo:{SPLIT_HINT}",
        _items_table(statement),
        [
            Chip("✅ Tudo meu", "mode:mine"),
            Chip("✂️ Dividir itens", "mode:split"),
            Chip("ℹ️ Detalhes", "details"),
            Chip("🗑️ Cancelar", "cancel"),
        ],
    )


def _item_prompt(owner_id: int, draft: Draft) -> Reply:
    items = draft.statement.items
    item = items[draft.index]
    chips = [
        Chip(("✓ " if pid in draft.selection else "") + name, f"toggle:{pid}")
        for pid, name in _people(active_only=True).items()
    ]
    chips.append(Chip("▶ Próximo", "next"))
    chips.append(Chip("Só eu", "solo"))
    if not draft.editing and draft.index < len(items) - 1:
        chips.append(Chip("Resto: igual a este", "rest"))
    chips.append(Chip("ℹ️ Detalhes", "details"))
    chips.append(Chip("🗑️ Cancelar", "cancel"))
    return Reply(
        f"Item {draft.index + 1}/{len(items)}: *{item.description}* ({format_brl(item.net_amount)}). "
        f"Quem participou? Toque para marcar e depois em *Próximo*.",
        None,
        chips,
    )


def _confirm_prompt(owner_id: int, draft: Draft) -> Reply:
    table, _ = _final_table(draft, owner_id)
    return Reply(
        f"Confere o resultado de *{_origin(draft.statement)}*. Posso gravar? "
        f"(Para ajustar, escreva, ex.: _o item 3 foi só da Ana_)",
        table,
        [
            Chip("✅ Gravar", "save"),
            Chip("✏️ Corrigir item", "fix"),
            Chip("🗑️ Cancelar", "cancel"),
        ],
    )


def _pick_prompt(draft: Draft) -> Reply:
    items = draft.statement.items
    if len(items) > MAX_PICK_BUTTONS:
        return Reply(
            f"Qual item você quer corrigir? Digite o número dele (1 a {len(items)}).",
            None,
            [Chip("↩ Voltar", "back")],
        )
    chips = [Chip(f"{i + 1}. {item.description[:16]}", f"fixitem:{i}") for i, item in enumerate(items)]
    chips.append(Chip("↩ Voltar", "back"))
    return Reply("Qual item você quer corrigir?", None, chips)


def _prompt(owner_id: int, draft: Draft) -> Reply:
    if draft.state == REVIEW:
        return _review_prompt(owner_id, draft)
    if draft.state == ITEM:
        return _item_prompt(owner_id, draft)
    if draft.state == CONFIRM:
        return _confirm_prompt(owner_id, draft)
    return _pick_prompt(draft)


def _with_note(reply: Reply, note: str) -> Reply:
    reply.text = f"{note}\n\n{reply.text}"
    return reply


def _after(owner_id: int, message: str) -> Reply:
    """Mostra `message` e, se houver outro documento na fila, já começa a conversa dele."""
    following = drafts.current(owner_id)
    if following is None:
        return Reply(message)
    reply = _prompt(owner_id, following)
    reply.text = f"{message}\n\nPróximo documento da fila:\n{reply.text}"
    return reply


def _details(owner_id: int, draft: Draft) -> Reply:
    """Dados para a pessoa se lembrar da compra: loja, endereço, data e ticket."""
    statement = draft.statement
    first = statement.items[0]
    lines = [f"ℹ️ *{_origin(statement)}*", f"Data: {statement.due_date}"]
    address = ", ".join(p for p in (first.street, first.number) if p)
    if address or first.city:
        lines.append("Endereço: " + " — ".join(p for p in (address, first.city) if p))
    if statement.qrcode:
        lines.append(f"Ticket: {statement.qrcode}")
    if statement.identifier and not statement.identifier.startswith(("pdf:", "pos:")):
        lines.append(f"Chave de acesso: {statement.identifier}")
    return _with_note(_prompt(owner_id, draft), "\n".join(lines))


# --- Entrada de documentos ---------------------------------------------------------

def add_document(owner_id: int, statement: NewStatement) -> Reply:
    """Registra um documento lido (ainda sem gravar) e começa a conversa, ou o enfileira."""
    if drafts.has_identifier(statement.identifier):
        return Reply("ℹ️ Esse documento já está em andamento.")

    draft = drafts.add(owner_id, statement)
    if drafts.count(owner_id) > 1:
        return Reply(
            f"✅ Li *{_origin(statement)}*: {format_brl(statement.total_amount)}. "
            f"Já está na fila. Para ver o documento que está em andamento, digite *continuar*."
        )
    return _prompt(owner_id, draft)


# --- Divisão por IA ----------------------------------------------------------------

def _ai_split(owner_id: int, draft: Draft, text: str) -> Reply:
    """A IA lê a frase do usuário e define quem dividiu cada item."""
    people = _people(active_only=True)
    items = draft.statement.items
    owner_name = people.get(owner_id) or (repository.get_person(owner_id) or {"name": "eu"})["name"]
    current = {
        index + 1: [people[pid] for pid in ids if pid in people]
        for index, ids in draft.assignments.items()
    } or None

    try:
        result = gemini_service.parse_split(
            text, [item.description for item in items], list(people.values()), owner_name, current
        )
    except GeminiError:
        logger.exception("Erro ao interpretar a divisão")
        return _with_note(_prompt(owner_id, draft), AI_FAIL_NOTE)

    by_name = {_norm(name): pid for pid, name in people.items()}
    assignments: dict[int, list[int]] = {}
    for entry in result.assignments:
        index = entry.item - 1
        ids = [by_name.get(_norm(name)) for name in entry.people]
        if not 0 <= index < len(items) or not ids or None in ids:
            return _with_note(_prompt(owner_id, draft), result.unclear or AI_UNCLEAR_NOTE)
        assignments[index] = sorted(set(ids))

    if result.unclear or len(assignments) != len(items):
        return _with_note(_prompt(owner_id, draft), result.unclear or AI_UNCLEAR_NOTE)

    draft.assignments = assignments
    draft.editing = False
    draft.state = CONFIRM
    return _prompt(owner_id, draft)


# --- Respostas do usuário (botões) -------------------------------------------------

def _enter_item(owner_id: int, draft: Draft, index: int) -> None:
    draft.state = ITEM
    draft.index = index
    draft.selection = list(draft.assignments.get(index, [owner_id]))


def _advance(owner_id: int, draft: Draft) -> Reply:
    """Vai para o próximo item, ou para a tabela final quando acabam (ou ao corrigir um item)."""
    last = draft.index >= len(draft.statement.items) - 1
    if draft.editing or last:
        draft.editing = False
        draft.state = CONFIRM
    else:
        _enter_item(owner_id, draft, draft.index + 1)
    return _prompt(owner_id, draft)


def _on_review(owner_id: int, draft: Draft, cmd: str) -> Optional[Reply]:
    if cmd == "mode:mine":
        draft.assignments = {i: [owner_id] for i in range(len(draft.statement.items))}
        draft.state = CONFIRM
        return _prompt(owner_id, draft)
    if cmd == "mode:split":
        draft.assignments = {}
        _enter_item(owner_id, draft, 0)
        return _prompt(owner_id, draft)
    return None


def _on_item(owner_id: int, draft: Draft, cmd: str) -> Optional[Reply]:
    if cmd.startswith("toggle:"):
        try:
            person_id = int(cmd.split(":", 1)[1])
        except ValueError:
            return None
        if person_id not in _people(active_only=True):
            return None
        if person_id in draft.selection:
            draft.selection.remove(person_id)
        else:
            draft.selection.append(person_id)
        return _prompt(owner_id, draft)

    if cmd == "solo":
        draft.selection = [owner_id]
        cmd = "next"

    if cmd in ("next", "rest"):
        if not draft.selection:
            return _with_note(_prompt(owner_id, draft), "Marque ao menos uma pessoa.")
        people = sorted(draft.selection)
        if cmd == "rest" and not draft.editing:
            for index in range(draft.index, len(draft.statement.items)):
                draft.assignments[index] = people
            draft.state = CONFIRM
            return _prompt(owner_id, draft)
        draft.assignments[draft.index] = people
        return _advance(owner_id, draft)
    return None


def _on_confirm(owner_id: int, draft: Draft, cmd: str) -> Optional[Reply]:
    if cmd == "fix":
        draft.state = PICK_ITEM
        return _prompt(owner_id, draft)
    if cmd != "save":
        return None

    table, shares = _final_table(draft, owner_id)
    draft.statement.owner_id = owner_id
    try:
        repository.save_statement(draft.statement, shares)
    except DuplicateStatementError:
        drafts.discard_current(owner_id)
        return _after(owner_id, "ℹ️ Esse documento já foi processado antes.")

    drafts.discard_current(owner_id)
    parts = [f"• {name}: {cell}" for name, cell in zip(table["columns"][4:], table["footer"][4:])]
    return _after(owner_id, "✅ Gravado! Parte de cada um:\n" + "\n".join(parts))


def _on_pick(owner_id: int, draft: Draft, cmd: str) -> Optional[Reply]:
    if cmd == "back":
        draft.state = CONFIRM
        return _prompt(owner_id, draft)
    if cmd.startswith("fixitem:") or cmd.isdigit():
        try:
            # botão: "fixitem:<posição a partir de 0>"; digitado: "<número a partir de 1>"
            index = int(cmd.split(":", 1)[1]) if ":" in cmd else int(cmd) - 1
        except ValueError:
            return None
        if not 0 <= index < len(draft.statement.items):
            return None
        draft.editing = True
        _enter_item(owner_id, draft, index)
        return _prompt(owner_id, draft)
    return None


_HANDLERS = {REVIEW: _on_review, ITEM: _on_item, CONFIRM: _on_confirm, PICK_ITEM: _on_pick}


def handle_message(owner_id: int, text: str) -> Reply:
    """Recebe o comando (valor de um botão) ou uma frase livre e devolve o próximo passo."""
    draft = drafts.current(owner_id)
    if draft is None:
        return help_reply()

    cmd = text.strip().lower()
    if cmd in _RESUME:
        return _prompt(owner_id, draft)
    if cmd in _CANCEL:
        drafts.discard_current(owner_id)
        return _after(owner_id, "🗑️ Documento cancelado. Nada foi gravado.")
    if cmd == "details":
        return _details(owner_id, draft)

    reply = _HANDLERS[draft.state](owner_id, draft, cmd)
    if reply is None:
        if draft.state == PICK_ITEM:
            return _with_note(_prompt(owner_id, draft), "Não entendi. Use os botões abaixo.")
        reply = _ai_split(owner_id, draft, text.strip())  # frase livre: a IA define a divisão
    drafts.save(draft)  # guarda o ponto da conversa (se o rascunho foi gravado/cancelado, não faz nada)
    return reply