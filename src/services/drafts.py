#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\drafts.py
"""Documentos lidos que ainda aguardam confirmação (rascunhos).

Ficam numa tabela própria (`drafts`), separada dos gastos: nada aqui entra em resumo ou relatório
até o usuário confirmar. Guardar no banco (e não em memória) mantém a conversa viva se o servidor
reiniciar ou se houver mais de um processo.

Cada pessoa tem uma fila: o rascunho mais antigo é o que está em conversa.
"""
import json
import time
from dataclasses import asdict, dataclass, field
from typing import Optional

from src import config
from src.core import repository
from src.core.repository import NewItem, NewStatement

# Estados da conversa
REVIEW = "review"        # mostrou o documento lido: "tudo meu" ou "dividir"?
ITEM = "item"            # perguntando quem participou de um item
CONFIRM = "confirm"      # mostrou a tabela final: gravar ou corrigir?
PICK_ITEM = "pick_item"  # escolhendo qual item corrigir


@dataclass
class Draft:
    statement: NewStatement
    state: str = REVIEW
    index: int = 0                                      # item atual (estado ITEM)
    selection: list[int] = field(default_factory=list)  # pessoas marcadas no item atual
    assignments: dict[int, list[int]] = field(default_factory=dict)  # item -> pessoas
    editing: bool = False                               # corrigindo um item já atribuído
    created_at: float = field(default_factory=time.time)
    id: Optional[int] = None                            # id da linha em `drafts`


def _dump(draft: Draft) -> str:
    return json.dumps(
        {
            "statement": asdict(draft.statement),
            "state": draft.state,
            "index": draft.index,
            "selection": draft.selection,
            "assignments": {str(k): v for k, v in draft.assignments.items()},
            "editing": draft.editing,
        }
    )


def _load(row) -> Draft:
    data = json.loads(row["payload"])
    raw = data["statement"]
    statement = NewStatement(**{**raw, "items": [NewItem(**item) for item in raw["items"]]})
    return Draft(
        statement=statement,
        state=data["state"],
        index=data["index"],
        selection=data["selection"],
        assignments={int(k): v for k, v in data["assignments"].items()},
        editing=data["editing"],
        created_at=row["created_at"],
        id=row["id"],
    )


def _purge() -> None:
    repository.delete_expired_drafts(time.time() - config.DRAFT_TTL_SECONDS)


def add(owner_id: int, statement: NewStatement) -> Draft:
    _purge()
    draft = Draft(statement=statement)
    draft.id = repository.insert_draft(owner_id, statement.identifier, _dump(draft), draft.created_at)
    return draft


def current(owner_id: int) -> Optional[Draft]:
    """Rascunho que está em conversa (o mais antigo da fila)."""
    _purge()
    rows = repository.list_drafts(owner_id)
    return _load(rows[0]) if rows else None


def count(owner_id: int) -> int:
    _purge()
    return len(repository.list_drafts(owner_id))


def save(draft: Draft) -> None:
    """Grava o estado atual da conversa. Se o rascunho já foi apagado, não faz nada."""
    if draft.id is not None:
        repository.update_draft(draft.id, _dump(draft))


def discard_current(owner_id: int) -> None:
    rows = repository.list_drafts(owner_id)
    if rows:
        repository.delete_draft(rows[0]["id"])


def has_identifier(identifier: Optional[str]) -> bool:
    """True se algum rascunho (de qualquer pessoa) já tem esse documento em andamento."""
    return repository.draft_identifier_exists(identifier)