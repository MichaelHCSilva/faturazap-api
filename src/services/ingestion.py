#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\ingestion.py
"""Leitura de documentos: transforma PDF, link de QR Code, chave de acesso ou foto em um rascunho.

Nada é gravado no banco aqui. O rascunho só é salvo depois que o usuário confirma
a divisão na conversa (ver conversation.py).
"""
import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Iterator, Optional
from urllib.parse import urlparse

import cv2
import numpy as np

from src import config
from src.core import repository
from src.core.models import ReceiptData, StatementData
from src.core.repository import NewItem, NewStatement
from src.services import gemini_service
from src.services.gemini_service import GeminiError

logger = logging.getLogger(__name__)

_ACCESS_KEY_IN_URL = re.compile(r"(?<!\d)\d{44}(?!\d)")
_SUM_TOLERANCE = 0.10    # diferença aceita (centavos de arredondamento) entre soma dos itens e total
_MAX_AUTO_ADJUST = 2.00  # diferença máxima (R$) entre itens e total que é ajustada automaticamente
_MAX_QR_WIDTH = 5000     # limite de largura ao ampliar a imagem na busca profunda do QR Code
DEFAULT_GUIDANCE = "A foto não está clara ou pegou só parte do cupom, então não consegui ler os itens com segurança."


class IngestionError(Exception):
    """Dados extraídos inválidos (ex.: valor total zerado, nenhum item)."""


class IncompleteReceiptError(IngestionError):
    """A foto está cortada ou ilegível e não foi possível recuperar os itens. A mensagem orienta o usuário."""


@dataclass
class IngestionResult:
    status: str  # "success" | "duplicate" | "failed"
    statement: Optional[NewStatement] = None
    error: Optional[str] = None
    reason: Optional[str] = None  # "ai_unavailable" | "incomplete" | "no_key_lookup" | "invalid_data" | "unknown"


# --- Helpers -----------------------------------------------------------------------

def _today() -> str:
    return date.today().strftime("%d/%m/%Y")


def _valid_number(number: Optional[str]) -> Optional[str]:
    """Descarta placeholders ("0", "S/N", vazio): número válido tem algum dígito de 1 a 9."""
    if number and re.search(r"[1-9]", str(number)):
        return str(number).strip()
    return None


def _access_key(value: Optional[str]) -> Optional[str]:
    """Chave de acesso válida = exatamente 44 dígitos."""
    digits = re.sub(r"\D", "", value or "")
    return digits if len(digits) == 44 else None


def _pos_identifier(data: ReceiptData, total: float, purchase_date: str) -> Optional[str]:
    """Identificador estável para comprovante de maquininha (sem chave de 44 dígitos)."""
    origin = re.sub(r"\D", "", data.cnpj or "") or re.sub(r"\W+", "", (data.store_name or "").lower())
    if not origin:
        return None
    raw = f"pos:{origin}:{purchase_date}:{total:.2f}"
    return "pos:" + hashlib.sha256(raw.encode()).hexdigest()[:24]


def _failure(exc: Exception) -> IngestionResult:
    if isinstance(exc, GeminiError):
        reason = "ai_unavailable"
    elif isinstance(exc, IncompleteReceiptError):
        reason = "incomplete"
    elif isinstance(exc, IngestionError):
        reason = "invalid_data"
    else:
        reason = "unknown"
    return IngestionResult("failed", error=str(exc), reason=reason)


def _is_fiscal_url(url: str) -> bool:
    """Aceita só http(s) nos domínios fiscais configurados."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme in {"http", "https"} and host.endswith(config.ALLOWED_QRCODE_HOST_SUFFIXES)


# --- Tratamento de imagem e QR Code (local, grátis) --------------------------------

def _qr_variants(gray: np.ndarray, deep: bool) -> Iterator[np.ndarray]:
    """Versões da imagem para tentar ler o QR Code. A busca profunda amplia e limpa metades da foto."""
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    yield gray
    yield cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    yield clahe.apply(gray)
    if not deep:
        return

    half = gray.shape[0] // 2
    for region in (gray[half:], gray[:half]):
        for scale in (1.5, 2.0, 3.0):
            if region.shape[1] * scale > _MAX_QR_WIDTH:
                continue
            zoomed = cv2.resize(region, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            clean = clahe.apply(zoomed)
            yield zoomed
            yield clean
            yield cv2.adaptiveThreshold(
                clean, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 21, 8
            )


def _extract_qrcode_url(image_bytes: bytes, deep: bool = False) -> Optional[str]:
    """Lê o QR Code fiscal localmente (grátis, sem IA). Usa o leitor WeChat, bem melhor com foto torta ou escura."""
    if not image_bytes:
        return None
    gray = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None or gray.size == 0:
        return None

    try:
        wechat = cv2.wechat_qrcode_WeChatQRCode()  # criado a cada leitura: não é seguro entre threads
    except (AttributeError, cv2.error):
        wechat = None  # opencv-contrib não instalado: usa só o leitor básico
    basic = cv2.QRCodeDetector()

    for variant in _qr_variants(gray, deep):
        texts: list[str] = []
        if wechat is not None:
            try:
                texts.extend(wechat.detectAndDecode(variant)[0])
            except cv2.error:
                pass
        try:
            texts.append(basic.detectAndDecode(variant)[0])
        except cv2.error:
            pass
        for text in texts:
            if text and _is_fiscal_url(text):
                return text.strip()
    return None


def _enhance_image(image_bytes: bytes) -> bytes:
    """Amplia, aumenta contraste e nitidez da foto para a IA conseguir ler texto pequeno ou apagado."""
    gray = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_GRAYSCALE)
    if gray is None or gray.size == 0:
        return image_bytes
    if max(gray.shape) < 2000:
        gray = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    gray = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8)).apply(gray)
    gray = cv2.addWeighted(gray, 1.6, cv2.GaussianBlur(gray, (0, 0), 1.2), -0.6, 0)
    ok, buffer = cv2.imencode(".jpg", gray, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    return buffer.tobytes() if ok else image_bytes


def _is_duplicate(identifier: Optional[str], qrcode_url: Optional[str] = None) -> bool:
    if not repository.identifier_exists(identifier):
        return False
    if qrcode_url:
        repository.delete_failed_qrcode(qrcode_url)
    return True


def _needs_better_image(data: ReceiptData) -> bool:
    """True se a foto está cortada ou ilegível: a IA avisou ou a soma dos itens não confere com o total."""
    if data.is_complete is False or data.is_legible is False:
        return True
    if not data.items or data.is_pos:
        return False
    items_sum = sum(i.amount or 0.0 for i in data.items)
    return abs(items_sum - (data.total_amount or 0.0)) > _MAX_AUTO_ADJUST


# --- Conversão para rascunho -------------------------------------------------------

def _reconcile_items(items: list[NewItem], total: float) -> None:
    """Distribui pequenas diferenças (descontos, arredondamento da nota) para a soma dos itens bater com o total."""
    amounts = [round(i.amount * 100) for i in items]
    base = sum(amounts)
    diff = round(total * 100) - base
    if diff == 0 or base <= 0 or abs(diff) > _MAX_AUTO_ADJUST * 100:
        return

    adjust = [round(diff * a / base) for a in amounts]
    leftover = diff - sum(adjust)
    step = 1 if leftover > 0 else -1
    by_value = sorted(range(len(items)), key=lambda k: amounts[k], reverse=True)
    for k in range(abs(leftover)):
        adjust[by_value[k % len(by_value)]] += step

    for item, cents, delta in zip(items, amounts, adjust):
        item.amount = round((cents + delta) / 100, 2)


def _receipt_to_statement(
    data: ReceiptData, card_name: str, qrcode: Optional[str], identifier: Optional[str]
) -> NewStatement:
    total = round(data.total_amount or 0.0, 2)
    if total <= 0:
        raise IngestionError("O valor total extraído é inválido ou zerado.")

    purchase_date = data.purchase_date or _today()
    number = _valid_number(data.number)

    def make_item(description: str, amount: float) -> NewItem:
        return NewItem(
            purchase_date=purchase_date,
            description=description,
            amount=amount,
            city=data.city,
            street=data.street,
            number=number,
        )

    if data.items:
        items = [
            make_item((i.description or "").strip() or "Item sem descrição", round(i.amount or 0.0, 2))
            for i in data.items
        ]
        _reconcile_items(items, total)
    elif data.is_pos:
        store = (data.store_name or "").strip()
        items = [make_item(f"Compra em {store}" if store else "Compra no cartão", total)]
    else:
        raise IngestionError("Nenhum item foi encontrado no documento.")

    if not identifier and data.is_pos:
        identifier = _pos_identifier(data, total, purchase_date)

    return NewStatement(
        card_name=card_name,
        store_name=data.store_name,
        due_date=purchase_date,
        total_amount=total,
        qrcode=qrcode,
        identifier=identifier,
        items=items,
    )


def _statement_from_pdf(data: StatementData, identifier: str) -> NewStatement:
    total = round(data.total_amount or 0.0, 2)
    if total <= 0:
        raise IngestionError("O valor total da fatura é inválido ou zerado.")
    if not data.items:
        raise IngestionError("Nenhuma compra foi encontrada na fatura.")

    fallback_date = data.due_date or _today()
    items = [
        NewItem(
            purchase_date=i.purchase_date or fallback_date,
            description=(i.description or "").strip() or "Sem descrição",
            amount=round(i.amount or 0.0, 2),
            city=i.city,
            street=i.street,
            number=_valid_number(i.number),
            installment=i.installment,
        )
        for i in data.items
    ]
    return NewStatement(
        card_name=(data.card_name or "").strip() or "Desconhecido",
        due_date=data.due_date,
        total_amount=total,
        barcode=data.barcode,
        qrcode=data.pix_payload,
        identifier=identifier,
        items=items,
    )


# --- Casos de uso ------------------------------------------------------------------

def read_pdf(pdf_bytes: bytes) -> IngestionResult:
    """Fatura/boleto em PDF. O hash do arquivo identifica o documento (evita gastar IA à toa)."""
    identifier = "pdf:" + hashlib.sha256(pdf_bytes).hexdigest()
    if _is_duplicate(identifier):
        return IngestionResult("duplicate")
    try:
        data = gemini_service.extract_statement_from_pdf(pdf_bytes)
        return IngestionResult("success", _statement_from_pdf(data, identifier))
    except Exception as exc:
        logger.exception("Erro ao ler a fatura em PDF")
        return _failure(exc)


def read_qrcode(url: str, owner_id: int) -> IngestionResult:
    """Link de QR Code da SEFAZ (o Gemini abre o link). Em falha, vai para a fila de reprocessamento."""
    if not _is_fiscal_url(url):
        return IngestionResult("failed", error="Link fora dos domínios fiscais permitidos.", reason="invalid_data")

    url_key = _ACCESS_KEY_IN_URL.search(url)
    url_key = url_key.group() if url_key else None
    if _is_duplicate(url_key, url):
        return IngestionResult("duplicate")

    try:
        data = gemini_service.extract_receipt_from_url(url)
        identifier = url_key or _access_key(data.access_key)
        if _is_duplicate(identifier, url):
            return IngestionResult("duplicate")
        statement = _receipt_to_statement(data, config.CARD_SEFAZ, qrcode=url, identifier=identifier)
    except Exception as exc:
        logger.exception("Erro ao ler o QR Code")
        result = _failure(exc)
        if result.reason != "invalid_data":
            _queue_failure(url, str(exc), owner_id)
        return result

    repository.delete_failed_qrcode(url)
    return IngestionResult("success", statement)


def read_access_key(access_key: str, owner_id: int) -> IngestionResult:
    """Chave de 44 dígitos digitada ou lida da foto. Só funciona com SEFAZ_KEY_URL_TEMPLATE configurado."""
    key = _access_key(access_key)
    if not key:
        return IngestionResult("failed", error="A chave precisa ter 44 dígitos.", reason="invalid_data")
    if _is_duplicate(key):
        return IngestionResult("duplicate")
    if not config.SEFAZ_KEY_URL_TEMPLATE:
        return IngestionResult("failed", error="Consulta por chave não configurada.", reason="no_key_lookup")
    return read_qrcode(config.SEFAZ_KEY_URL_TEMPLATE.format(access_key=key), owner_id)


def read_image(image_bytes: bytes, mime_type: str = "image/jpeg", owner_id: int = 0) -> IngestionResult:
    """Foto de cupom. Só lista o que está legível ou veio do QR Code; se não der, orienta o usuário.

    1) QR Code local -> 2) IA lê a foto -> 3) se ruim: QR com zoom/limpeza -> 4) IA relê a foto tratada
    -> 5) chave de acesso -> 6) pede ao usuário uma foto melhor, o QR Code ou a chave.
    """
    qr_url = _extract_qrcode_url(image_bytes)
    if qr_url:
        return read_qrcode(qr_url, owner_id)

    try:
        data = gemini_service.extract_receipt_from_image(image_bytes, mime_type)
        if _needs_better_image(data):
            logger.info("Foto cortada ou ilegível; tentando QR Code com zoom e limpeza")
            qr_url = _extract_qrcode_url(image_bytes, deep=True)
            if qr_url:
                result = read_qrcode(qr_url, owner_id)
                if result.status != "failed":
                    return result

            logger.info("Relendo a foto tratada (ampliada e com contraste) com raciocínio ativado")
            data = gemini_service.extract_receipt_from_image(_enhance_image(image_bytes), "image/jpeg", thorough=True)
            if _needs_better_image(data):
                key = _access_key(data.access_key)
                if key and config.SEFAZ_KEY_URL_TEMPLATE:
                    result = read_access_key(key, owner_id)
                    if result.status != "failed":
                        return result
                raise IncompleteReceiptError(data.guidance or DEFAULT_GUIDANCE)

        identifier = _access_key(data.access_key)
        if _is_duplicate(identifier):
            return IngestionResult("duplicate")
        statement = _receipt_to_statement(data, config.CARD_WHATSAPP, qrcode=None, identifier=identifier)
    except IncompleteReceiptError as exc:
        logger.warning("Foto não utilizável: %s", exc)
        return _failure(exc)
    except Exception as exc:
        logger.exception("Erro ao ler a foto do cupom")
        return _failure(exc)
    return IngestionResult("success", statement)


def reprocess_failed_qrcodes() -> tuple[dict[str, int], list[tuple[int, NewStatement]]]:
    """Tenta de novo os links da fila. Devolve a contagem e os rascunhos (dono, documento)."""
    counts = {"success": 0, "duplicate": 0, "failed": 0, "skipped": 0}
    ready: list[tuple[int, NewStatement]] = []
    for row in repository.list_failed_qrcodes():
        if row["owner_id"] is None:
            counts["skipped"] += 1
            continue
        result = read_qrcode(row["qrcode_url"], row["owner_id"])
        counts[result.status] += 1
        if result.status == "success":
            ready.append((row["owner_id"], result.statement))
    return counts, ready


def _queue_failure(url: str, error: str, owner_id: int) -> None:
    try:
        repository.save_failed_qrcode(url, error, owner_id)
    except Exception:
        logger.exception("Não foi possível gravar o link na fila de falhas")