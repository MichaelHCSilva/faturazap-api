#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\core\models.py
"""Esquemas devolvidos pelo Gemini (usados como response_schema)."""
from typing import Optional

from pydantic import BaseModel


class ReceiptItem(BaseModel):
    description: str
    quantity: Optional[float] = None    # quantidade comprada (ex.: 2, 0.25 para kg)
    unit: Optional[str] = None          # unidade (UN, KG, L...)
    unit_price: Optional[float] = None  # valor unitário
    discount: Optional[float] = None    # desconto do item (valor positivo)
    amount: float                       # valor total do item


class ReceiptData(BaseModel):
    """Dados de um cupom fiscal (NFC-e) ou comprovante de pagamento, vindo de link ou foto."""
    store_name: Optional[str]
    cnpj: Optional[str]
    purchase_date: Optional[str]
    access_key: Optional[str]
    city: Optional[str]
    street: Optional[str]
    number: Optional[str]
    total_amount: Optional[float]
    is_pos: Optional[bool] = False
    items: list[ReceiptItem]
    is_complete: Optional[bool] = True   # false: imagem cortada ou faltam itens
    is_legible: Optional[bool] = True    # false: texto borrado, escuro, com reflexo ou ilegível
    guidance: Optional[str] = None       # o que está ruim na imagem e o que o usuário deve enviar


class StatementItem(BaseModel):
    purchase_date: Optional[str]
    description: Optional[str]
    city: Optional[str]
    street: Optional[str]
    number: Optional[str]
    amount: Optional[float]
    installment: Optional[str]


class StatementData(BaseModel):
    """Dados de uma fatura de cartão ou boleto em PDF."""
    card_name: Optional[str]
    due_date: Optional[str]
    total_amount: Optional[float]
    barcode: Optional[str]
    pix_payload: Optional[str]
    items: list[StatementItem]


class SplitAssignment(BaseModel):
    """Quem dividiu um item (item numerado a partir de 1)."""
    item: int
    people: list[str]


class SplitData(BaseModel):
    """Divisão do cupom interpretada a partir da frase do usuário."""
    assignments: list[SplitAssignment]
    unclear: Optional[str] = None  # pergunta curta quando a frase for ambígua