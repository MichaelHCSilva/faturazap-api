#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\ingestion.py
"""Leitura de documentos: transforma PDF, link de QR Code ou foto em um rascunho.

Regra de ouro: os dados de um cupom fiscal vêm SEMPRE do link da nota (QR Code), nunca da leitura da foto.
A foto só serve para decodificar o QR Code, localmente e sem IA. Exceção: comprovante de maquininha,
que não tem QR Code e é lido pela IA. Sem QR legível, o código mede a foto e devolve o motivo
(dark, blurry, qr_small, qr_unreadable, no_qr) para o chat orientar o usuário.

Nada é gravado no banco aqui. O rascunho só é salvo depois que o usuário confirma
a divisão na conversa (ver conversation.py).
"""
import hashlib
import logging
import re
import time
from dataclasses import dataclass
from datetime import date
from typing import Iterator, Optional
from urllib.parse import urlparse

import cv2
import numpy as np

try:
    import zxingcpp  # leitor de QR Code muito bom com foto inclinada ou torta
except ImportError:  # sem a biblioteca, usa só os leitores do OpenCV
    zxingcpp = None

from src import config
from src.core import repository
from src.core.models import ReceiptData, StatementData
from src.core.repository import NewItem, NewStatement
from src.services import gemini_service
from src.services.gemini_service import GeminiError

logger = logging.getLogger(__name__)

_ACCESS_KEY_IN_URL = re.compile(r"(?<!\d)\d{44}(?!\d)")
_SUM_TOLERANCE = 0.10  # diferença aceita (centavos) entre a soma dos itens e o total
NO_QR_TEXT = "Não foi possível localizar o QR Code na foto."
KEY_ONLY_TEXT = "A chave de acesso foi identificada, mas só com ela não é possível obter os dados da nota."
POS_UNCLEAR_TEXT = "Não foi possível ler o valor do comprovante. Envie uma foto mais nítida, com o comprovante inteiro."


class IngestionError(Exception):
    """Dados extraídos inválidos (ex.: valor total zerado, nenhum item)."""


class IncompleteReceiptError(IngestionError):
    """Não foi possível obter os dados com segurança. `reason` diz o que o usuário deve corrigir."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass
class IngestionResult:
    status: str  # "success" | "duplicate" | "failed"
    statement: Optional[NewStatement] = None
    error: Optional[str] = None
    # "ai_unavailable" | "invalid_data" | "unknown" | motivos de foto:
    # "dark" | "blurry" | "qr_small" | "qr_unreadable" | "no_qr" | "key_only" | "pos_unclear"
    reason: Optional[str] = None


# --- Helpers -----------------------------------------------------------------------

def _today() -> str:
    return date.today().strftime("%d/%m/%Y")


def _valid_number(number: Optional[str]) -> Optional[str]:
    """Descarta placeholders ("0", "S/N", vazio): número válido tem algum dígito de 1 a 9."""
    if number and re.search(r"[1-9]", str(number)):
        return str(number).strip()
    return None


def _access_key(value: Optional[str]) -> Optional[str]:
    """Chave de acesso válida: 44 dígitos e dígito verificador (módulo 11) correto."""
    digits = re.sub(r"\D", "", value or "")
    if len(digits) != 44:
        return None
    total, weight = 0, 2
    for char in reversed(digits[:43]):
        total += int(char) * weight
        weight = 2 if weight == 9 else weight + 1
    rest = total % 11
    check = 0 if rest in (0, 1) else 11 - rest
    return digits if check == int(digits[43]) else None


def _pos_identifier(data: ReceiptData, total: float, purchase_date: str) -> Optional[str]:
    """Identificador estável para comprovante de maquininha (sem chave de 44 dígitos)."""
    origin = re.sub(r"\D", "", data.cnpj or "") or re.sub(r"\W+", "", (data.store_name or "").lower())
    if not origin:
        return None
    raw = f"pos:{origin}:{purchase_date}:{total:.2f}"
    return "pos:" + hashlib.sha256(raw.encode()).hexdigest()[:24]


def _failure(exc: Exception) -> IngestionResult:
    if isinstance(exc, IncompleteReceiptError):
        return IngestionResult("failed", error=str(exc), reason=exc.reason)
    if isinstance(exc, GeminiError):
        reason = "ai_unavailable"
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


def _is_duplicate(identifier: Optional[str], qrcode_url: Optional[str] = None) -> bool:
    if not repository.identifier_exists(identifier):
        return False
    if qrcode_url:
        repository.delete_failed_qrcode(qrcode_url)
    return True


def _items_short(data: ReceiptData) -> bool:
    """True se a soma dos itens lidos é MENOR que o total: provavelmente a IA deixou itens de fora."""
    if not data.items:
        return False
    gross = sum(i.amount or 0.0 for i in data.items)
    return gross + _SUM_TOLERANCE < (data.total_amount or 0.0)


# --- Imagem e QR Code (tudo local, grátis, sem IA) ---------------------------------

def _decode_gray(image_bytes: bytes) -> Optional[np.ndarray]:
    if not image_bytes:
        return None
    gray = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_GRAYSCALE)
    return gray if gray is not None and gray.size else None


def _fit_scan_width(gray: np.ndarray, max_width: int = config.QR_SCAN_MAX_WIDTH) -> np.ndarray:
    """Reduz imagens gigantes antes de varrer variantes, mantendo nitidez."""
    h, w = gray.shape[:2]
    if w <= max_width:
        return gray
    scale = max_width / w
    return cv2.resize(gray, (max_width, max(1, int(h * scale))), interpolation=cv2.INTER_AREA)


def _jpeg_for_ai(gray: np.ndarray) -> bytes:
    """JPEG em tons de cinza e largura limitada: menos bytes e menos tokens na chamada da IA."""
    small = _fit_scan_width(gray, config.AI_IMAGE_MAX_WIDTH)
    ok, buffer = cv2.imencode(".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
    return buffer.tobytes() if ok else b""


def _otsu(gray: np.ndarray) -> np.ndarray:
    return cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]


def _paper_region(gray: np.ndarray) -> Optional[np.ndarray]:
    """Recorta o cupom (papel claro sobre fundo escuro) para o QR Code ocupar mais da imagem."""
    blur = cv2.GaussianBlur(gray, (9, 9), 0)
    mask = cv2.morphologyEx(_otsu(blur), cv2.MORPH_CLOSE, np.ones((25, 25), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    x, y, w, h = cv2.boundingRect(max(contours, key=cv2.contourArea))
    if w * h < gray.size * 0.05:
        return None
    return gray[y : y + h, x : x + w]


def _find_quad(gray: np.ndarray, basic: cv2.QRCodeDetector) -> Optional[np.ndarray]:
    """Cantos (4x2) do QR Code, mesmo quando ele não pôde ser decodificado."""
    try:
        found, points = basic.detect(gray)
    except cv2.error:
        return None
    if not found or points is None:
        return None
    quad = points.reshape(-1, 2).astype(np.float32)
    return quad if quad.shape == (4, 2) else None


def _warp_quad(gray: np.ndarray, quad: np.ndarray, size: int = 900) -> np.ndarray:
    """Corrige a perspectiva: devolve o QR Code de frente, ampliado e com margem branca."""
    margin = int(size * 0.12)
    target = np.float32([[margin, margin], [size - margin, margin], [size - margin, size - margin], [margin, size - margin]])
    matrix = cv2.getPerspectiveTransform(quad, target)
    return cv2.warpPerspective(gray, matrix, (size, size), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def _quick_variants(work: np.ndarray, clahe) -> Iterator[np.ndarray]:
    yield work
    yield clahe.apply(work)


def _deep_variants(work: np.ndarray, clahe) -> Iterator[np.ndarray]:
    """Versões extras, da mais promissora para a menos: perspectiva, redução de ruído, zoom em regiões."""
    quad = _find_quad(work, cv2.QRCodeDetector())
    if quad is not None:
        warped = _warp_quad(work, quad)
        clean = clahe.apply(warped)
        otsu = _otsu(clean)
        yield warped
        yield clean
        yield otsu
        yield cv2.bitwise_not(otsu)

    for factor in (0.5, 0.33):  # foto grande com ruído de impressão: reduzir suaviza
        small = cv2.resize(work, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA)
        yield small
        yield _otsu(clahe.apply(small))

    regions = []
    paper = _paper_region(work)
    if paper is not None:
        regions.append(paper[int(paper.shape[0] * 0.45):])
        regions.append(paper)
    regions.append(work[work.shape[0] // 2:])
    for region in regions:
        if region.size == 0 or region.shape[1] == 0:
            continue
        scale = min(max(1200 / region.shape[1], 1.0), config.MAX_QR_WIDTH / region.shape[1])
        clean = clahe.apply(cv2.resize(region, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC))
        otsu = _otsu(clean)
        yield clean
        yield otsu
        yield cv2.bitwise_not(otsu)


def _decode_qr_texts(variant: np.ndarray, wechat, basic) -> list[str]:
    """Textos de QR Code lidos em uma versão da imagem. Tenta zxing, depois WeChat e o leitor básico."""
    texts: list[str] = []
    if zxingcpp is not None:
        try:
            texts.extend(result.text for result in zxingcpp.read_barcodes(variant))
        except Exception:
            pass
    if not texts and wechat is not None:
        try:
            decoded, _ = wechat.detectAndDecode(variant)
            texts.extend(decoded if isinstance(decoded, (list, tuple)) else [decoded] if decoded else [])
        except cv2.error:
            pass
    if not texts:
        try:
            decoded, _, _ = basic.detectAndDecode(variant)
            if decoded:
                texts.append(decoded)
        except cv2.error:
            pass
    return texts


def _qr_from_gray(gray: np.ndarray, deep: bool) -> Optional[str]:
    """Lê o QR Code fiscal. Rápido por padrão; com deep=True tenta variantes até o limite de tempo."""
    try:
        wechat = cv2.wechat_qrcode_WeChatQRCode()  # criado a cada leitura: não é seguro entre threads
    except (AttributeError, cv2.error):
        wechat = None
    basic = cv2.QRCodeDetector()
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    work = _fit_scan_width(gray)

    variants = _deep_variants(work, clahe) if deep else _quick_variants(work, clahe)
    deadline = time.monotonic() + config.QR_DEEP_SECONDS
    for variant in variants:
        for text in _decode_qr_texts(variant, wechat, basic):
            if text and _is_fiscal_url(text):
                return text.strip()
        if deep and time.monotonic() > deadline:
            logger.info("Busca profunda do QR Code atingiu o limite de tempo")
            break
    return None


def _diagnose(gray: np.ndarray) -> str:
    """Por que a foto não rendeu um QR Code legível. Medido localmente, sem IA."""
    work = _fit_scan_width(gray)
    area = _paper_region(work)
    area = work if area is None else area
    brightness = float(np.percentile(area, 95))
    sharpness = float(cv2.Laplacian(area, cv2.CV_64F).var())
    quad = _find_quad(work, cv2.QRCodeDetector())
    qr_width = float(np.linalg.norm(quad[1] - quad[0])) if quad is not None else 0.0
    logger.info("Foto sem QR legível: brilho=%.0f nitidez=%.0f largura_qr=%.0f", brightness, sharpness, qr_width)

    if brightness < config.PHOTO_MIN_BRIGHTNESS:
        return "dark"
    if sharpness < config.PHOTO_MIN_SHARPNESS:
        return "blurry"
    if quad is None:
        return "no_qr"
    return "qr_small" if qr_width < config.QR_MIN_WIDTH_PX else "qr_unreadable"


# --- Conversão para rascunho -------------------------------------------------------

def _receipt_to_statement(
    data: ReceiptData, card_name: str, qrcode: Optional[str], identifier: Optional[str]
) -> NewStatement:
    total = round(data.total_amount or 0.0, 2)
    if total <= 0:
        raise IngestionError("O valor total extraído é inválido ou zerado.")

    purchase_date = data.purchase_date or _today()
    number = _valid_number(data.number)

    def make_item(description: str, amount: float, **extra) -> NewItem:
        return NewItem(
            purchase_date=purchase_date,
            description=description,
            amount=amount,
            city=data.city,
            street=data.street,
            number=number,
            **extra,
        )

    if data.items:
        items = [
            make_item(
                (i.description or "").strip() or "Item sem descrição",
                round(i.amount or 0.0, 2),
                quantity=i.quantity,
                unit=(i.unit or "").strip().upper() or None,
                unit_price=i.unit_price,
                discount=round(abs(i.discount or 0.0), 2),
            )
            for i in data.items
        ]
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
        if _items_short(data):
            logger.info("Itens da nota não somam o total; relendo o link com raciocínio ativado")
            data = gemini_service.extract_receipt_from_url(url, thorough=True)
            if _items_short(data):
                logger.warning("Soma dos itens ainda menor que o total após a releitura: %s", url)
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


def read_access_key(access_key: str, owner_id: int = 0) -> IngestionResult:
    """Chave de 44 dígitos. Não abre a nota (a consulta por chave exige captcha): só detecta duplicado e pede o QR Code."""
    key = _access_key(access_key)
    if not key:
        return IngestionResult("failed", error="A chave de acesso é inválida. Confira os 44 números.", reason="invalid_data")
    if _is_duplicate(key):
        return IngestionResult("duplicate")
    return _failure(IncompleteReceiptError("key_only", KEY_ONLY_TEXT))


def _read_pos_photo(gray: np.ndarray) -> IngestionResult:
    """Foto sem QR Code e nítida: única chamada de IA. Lê comprovante de maquininha ou reconhece cupom sem QR."""
    data = gemini_service.extract_pos_from_image(_jpeg_for_ai(gray))

    if not data.is_pos:
        key = _access_key(data.access_key)
        if key:
            return IngestionResult("duplicate") if _is_duplicate(key) else _failure(
                IncompleteReceiptError("key_only", KEY_ONLY_TEXT)
            )
        raise IncompleteReceiptError("no_qr", NO_QR_TEXT)

    if data.is_legible is False or data.is_complete is False or (data.total_amount or 0.0) <= 0:
        raise IncompleteReceiptError("pos_unclear", data.guidance or POS_UNCLEAR_TEXT)

    statement = _receipt_to_statement(data, config.CARD_WHATSAPP, qrcode=None, identifier=None)
    if _is_duplicate(statement.identifier):
        return IngestionResult("duplicate")
    return IngestionResult("success", statement)


def read_image(image_bytes: bytes, mime_type: str = "image/jpeg", owner_id: int = 0) -> IngestionResult:
    """Foto de cupom. Dados de NFC-e vêm SEMPRE do link do QR Code, nunca da leitura da foto.

    1) QR Code local, rápido; 2) QR Code local, busca profunda (perspectiva, ruído, zoom);
    3) sem QR: o código mede a foto e devolve o motivo (sem IA); 4) só se a foto estiver boa e sem QR,
    uma chamada de IA para ler comprovante de maquininha.
    """
    gray = _decode_gray(image_bytes)
    if gray is None:
        return _failure(IncompleteReceiptError("no_qr", NO_QR_TEXT))

    qr_url = _qr_from_gray(gray, deep=False) or _qr_from_gray(gray, deep=True)
    if qr_url:
        return read_qrcode(qr_url, owner_id)

    reason = _diagnose(gray)
    if reason != "no_qr":
        return _failure(IncompleteReceiptError(reason, NO_QR_TEXT))

    try:
        return _read_pos_photo(gray)
    except IncompleteReceiptError as exc:
        logger.warning("Foto sem QR Code utilizável: %s", exc)
        return _failure(exc)
    except Exception as exc:
        logger.exception("Erro ao ler a foto")
        return _failure(exc)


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