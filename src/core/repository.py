#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\core\repository.py
"""Acesso a dados: todo SQL do projeto fica aqui."""
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Optional, Sequence

from src.core.database import get_connection
from src.core.phones import normalize_phone, phone_variants


class DuplicateStatementError(Exception):
    """Já existe um extrato com o mesmo identifier (chave de acesso ou hash do PDF)."""


class DuplicatePersonError(Exception):
    """Já existe uma pessoa com esse nome ou telefone."""


@dataclass
class NewItem:
    purchase_date: str
    description: str
    amount: float                       # valor total do item, antes do desconto
    city: Optional[str] = None
    street: Optional[str] = None
    number: Optional[str] = None
    installment: Optional[str] = None
    quantity: Optional[float] = None
    unit: Optional[str] = None
    unit_price: Optional[float] = None
    discount: Optional[float] = 0.0

    @property
    def net_amount(self) -> float:
        """Valor do item depois do desconto: é a base da divisão e do que é gravado."""
        return round(max(self.amount - (self.discount or 0.0), 0.0), 2)


@dataclass
class NewStatement:
    card_name: str
    total_amount: float
    owner_id: Optional[int] = None
    due_date: Optional[str] = None
    store_name: Optional[str] = None
    barcode: Optional[str] = None
    qrcode: Optional[str] = None
    identifier: Optional[str] = None
    items: list[NewItem] = field(default_factory=list)


@contextmanager
def _raise_on_unique(error: Exception):
    """Converte violação de UNIQUE do SQLite no erro de negócio informado."""
    try:
        yield
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise error from exc
        raise


def _exists(table: str, identifier: Optional[str]) -> bool:
    if not identifier:
        return False
    with get_connection() as conn:
        row = conn.execute(f"SELECT 1 FROM {table} WHERE identifier = ? LIMIT 1", (identifier,)).fetchone()
    return row is not None


# --- Pessoas -----------------------------------------------------------------------

_PERSON_COLUMNS = "id, name, phone, active"


def create_person(name: str, phone: Optional[str] = None) -> int:
    """Cadastra uma pessoa. O telefone é padronizado (levanta ValueError se for inválido)."""
    normalized = normalize_phone(phone) if phone else None
    with get_connection() as conn, _raise_on_unique(DuplicatePersonError(name)):
        cursor = conn.execute("INSERT INTO people (name, phone) VALUES (?, ?)", (name, normalized))
    return cursor.lastrowid


def update_person(person_id: int, phone: Optional[str] = None, active: Optional[bool] = None) -> bool:
    """Atualiza telefone e/ou situação (ativo). Retorna False se a pessoa não existe."""
    fields, values = [], []
    if phone is not None:
        fields.append("phone = ?")
        values.append(normalize_phone(phone))
    if active is not None:
        fields.append("active = ?")
        values.append(int(active))
    if not fields:
        return get_person(person_id) is not None

    with get_connection() as conn, _raise_on_unique(DuplicatePersonError(phone)):
        cursor = conn.execute(f"UPDATE people SET {', '.join(fields)} WHERE id = ?", (*values, person_id))
    return cursor.rowcount > 0


def list_people(active_only: bool = False) -> list[sqlite3.Row]:
    where = " WHERE active = 1" if active_only else ""
    with get_connection() as conn:
        return conn.execute(f"SELECT {_PERSON_COLUMNS} FROM people{where} ORDER BY id").fetchall()


def get_person(person_id: int) -> Optional[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(f"SELECT {_PERSON_COLUMNS} FROM people WHERE id = ?", (person_id,)).fetchone()


def get_person_by_phone(phone: str) -> Optional[sqlite3.Row]:
    """Acha a pessoa pelo telefone, aceitando qualquer formatação (e o nono dígito)."""
    try:
        variants = phone_variants(normalize_phone(phone))
    except ValueError:
        return None
    marks = ",".join("?" * len(variants))
    with get_connection() as conn:
        return conn.execute(
            f"SELECT {_PERSON_COLUMNS} FROM people WHERE phone IN ({marks})", variants
        ).fetchone()


# --- Mensagens do WhatsApp ---------------------------------------------------------

def mark_message_processed(message_id: str) -> bool:
    """Registra a mensagem. Retorna False se ela já tinha sido recebida (reenvio da Meta)."""
    with get_connection() as conn:
        cursor = conn.execute("INSERT OR IGNORE INTO processed_messages (message_id) VALUES (?)", (message_id,))
    return cursor.rowcount == 1


# --- Rascunhos (documentos lidos, aguardando confirmação) --------------------------

def insert_draft(owner_id: int, identifier: Optional[str], payload: str, created_at: float) -> int:
    with get_connection() as conn:
        cursor = conn.execute(
            "INSERT INTO drafts (owner_id, identifier, payload, created_at) VALUES (?, ?, ?, ?)",
            (owner_id, identifier, payload, created_at),
        )
    return cursor.lastrowid


def update_draft(draft_id: int, payload: str) -> None:
    """Atualiza o rascunho. Se ele já foi apagado (gravado ou cancelado), não faz nada."""
    with get_connection() as conn:
        conn.execute("UPDATE drafts SET payload = ? WHERE id = ?", (payload, draft_id))


def list_drafts(owner_id: int) -> list[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute(
            "SELECT id, payload, created_at FROM drafts WHERE owner_id = ? ORDER BY id", (owner_id,)
        ).fetchall()


def delete_draft(draft_id: int) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM drafts WHERE id = ?", (draft_id,))


def delete_expired_drafts(older_than: float) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM drafts WHERE created_at < ?", (older_than,))


def draft_identifier_exists(identifier: Optional[str]) -> bool:
    return _exists("drafts", identifier)


# --- Extratos ----------------------------------------------------------------------

def identifier_exists(identifier: Optional[str]) -> bool:
    """True se um documento com esse identifier já foi gravado."""
    return _exists("statements", identifier)


def _get_or_create_card(conn: sqlite3.Connection, name: str) -> int:
    conn.execute("INSERT OR IGNORE INTO cards (name) VALUES (?)", (name,))
    return conn.execute("SELECT id FROM cards WHERE name = ?", (name,)).fetchone()["id"]


def save_statement(statement: NewStatement, shares: Sequence[tuple[int, int, int]] = ()) -> int:
    """Grava extrato, itens e divisão numa única transação. Retorna o id do extrato.

    `shares` é uma lista de (posição do item, id da pessoa, centavos). O valor gravado de cada item
    é o líquido (depois do desconto), o mesmo que serviu de base para a divisão.
    """
    with get_connection() as conn:
        card_id = _get_or_create_card(conn, statement.card_name)
        with _raise_on_unique(DuplicateStatementError(statement.identifier)):
            statement_id = conn.execute(
                """
                INSERT INTO statements
                    (card_id, owner_id, store_name, due_date, total_amount, barcode, qrcode, identifier)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    card_id,
                    statement.owner_id,
                    statement.store_name,
                    statement.due_date,
                    statement.total_amount,
                    statement.barcode,
                    statement.qrcode,
                    statement.identifier,
                ),
            ).lastrowid

        item_ids = [
            conn.execute(
                """
                INSERT INTO statement_items
                    (statement_id, purchase_date, description, city, street, number, amount, installment)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    statement_id,
                    i.purchase_date,
                    i.description,
                    i.city,
                    i.street,
                    i.number,
                    i.net_amount,
                    i.installment,
                ),
            ).lastrowid
            for i in statement.items
        ]

        conn.executemany(
            "INSERT INTO item_shares (item_id, person_id, amount_cents) VALUES (?, ?, ?)",
            [(item_ids[index], person_id, cents) for index, person_id, cents in shares],
        )
    return statement_id


# --- Consultas por pessoa ----------------------------------------------------------

def get_person_totals(person_id: int) -> list[sqlite3.Row]:
    """Quanto a pessoa gastou por origem (cartão, cupom...)."""
    with get_connection() as conn:
        return conn.execute(
            """
            SELECT c.name AS origin,
                   SUM(sh.amount_cents) AS total_cents,
                   COUNT(DISTINCT s.id) AS statements_count
            FROM item_shares sh
            JOIN statement_items i ON i.id = sh.item_id
            JOIN statements s ON s.id = i.statement_id
            JOIN cards c ON c.id = s.card_id
            WHERE sh.person_id = ?
            GROUP BY c.id
            ORDER BY total_cents DESC
            """,
            (person_id,),
        ).fetchall()


def get_person_entries(person_id: int, limit: int = 20) -> list[sqlite3.Row]:
    """Últimos lançamentos da pessoa (a parte dela em cada item)."""
    with get_connection() as conn:
        return conn.execute(
            """
            SELECT s.id AS statement_id,
                   COALESCE(s.store_name, c.name) AS origin,
                   i.purchase_date, i.description, sh.amount_cents
            FROM item_shares sh
            JOIN statement_items i ON i.id = sh.item_id
            JOIN statements s ON s.id = i.statement_id
            JOIN cards c ON c.id = s.card_id
            WHERE sh.person_id = ?
            ORDER BY s.id DESC, i.id
            LIMIT ?
            """,
            (person_id, limit),
        ).fetchall()


# --- Fila de QR Codes que falharam -------------------------------------------------

def save_failed_qrcode(url: str, error_message: str, owner_id: Optional[int] = None) -> None:
    with get_connection() as conn:
        conn.execute(
            """
            INSERT INTO failed_qrcodes (qrcode_url, error_message, owner_id) VALUES (?, ?, ?)
            ON CONFLICT(qrcode_url) DO UPDATE SET
                error_message = excluded.error_message,
                owner_id = COALESCE(failed_qrcodes.owner_id, excluded.owner_id)
            """,
            (url, error_message, owner_id),
        )


def list_failed_qrcodes() -> list[sqlite3.Row]:
    with get_connection() as conn:
        return conn.execute("SELECT qrcode_url, owner_id FROM failed_qrcodes ORDER BY id").fetchall()


def delete_failed_qrcode(url: str) -> None:
    with get_connection() as conn:
        conn.execute("DELETE FROM failed_qrcodes WHERE qrcode_url = ?", (url,))