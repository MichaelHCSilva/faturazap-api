#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\ingestion.py

"""Leitura de documentos: transforma PDF, link de QR Code ou foto em um rascunho.

Nada é gravado no banco aqui. O rascunho só é salvo depois que o usuário confirma
a divisão na conversa (ver conversation.py).
"""
import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Optional
from urllib.parse import urlparse

import cv2
import numpy as np

from src import config
from src.core import repository
from src.core.models import ReceiptData, StatementData
from src.core.repository import NewItem, NewStatement
from src.services import gemini_service
from src.services.gemini_service import GeminiError
from src.services.sefaz_scraper import ScraperError, fetch_page_text, normalize_access_key

logger = logging.getLogger(__name__)

_ACCESS_KEY_IN_URL = re.compile(r"(?<!\d)\d{44}(?!\d)")


class IngestionError(Exception):
    """Dados extraídos inválidos (ex.: valor total zerado, nenhum item)."""


@dataclass
class IngestionResult:
    status: str  # "success" | "duplicate" | "failed"
    statement: Optional[NewStatement] = None  # rascunho, só quando status == "success"
    error: Optional[str] = None
    reason: Optional[str] = None  # "ai_unavailable" | "sefaz" | "invalid_data" | "unknown"


# --- Helpers -----------------------------------------------------------------------

def _today() -> str:
    return date.today().strftime("%d/%m/%Y")


def _valid_number(number: Optional[str]) -> Optional[str]:
    """Descarta placeholders ("0", "S/N", vazio): número válido tem algum dígito de 1 a 9."""
    if number and re.search(r"[1-9]", str(number)):
        return str(number).strip()
    return None


def _normalize_access_key(value: Optional[str]) -> Optional[str]:
    return normalize_access_key(value)


def _pos_identifier(data: ReceiptData, total: float, purchase_date: str) -> Optional[str]:
    """Gera identificador estável para comprovante de maquininha sem chave de 44 dígitos."""
    cnpj_digits = re.sub(r"\D", "", data.cnpj or "")
    store_slug = re.sub(r"\W+", "", (data.store_name or "").lower())
    origin = cnpj_digits or store_slug
    if not origin:
        return None
    raw = f"pos:{origin}:{purchase_date}:{total:.2f}"
    return "pos:" + hashlib.sha256(raw.encode()).hexdigest()[:24]


def _access_key_from_url(url: str) -> Optional[str]:
    match = _ACCESS_KEY_IN_URL.search(url)
    return match.group() if match else None


def _classify_failure(exc: Exception) -> str:
    """Classifica o motivo da falha para orientar a mensagem ao usuário."""
    if isinstance(exc, GeminiError):
        return "ai_unavailable"
    if isinstance(exc, ScraperError):
        return "sefaz"
    if isinstance(exc, IngestionError):
        return "invalid_data"
    return "unknown"


def _is_fiscal_url(url: str) -> bool:
    """Aceita apenas URLs HTTP/HTTPS nos domínios fiscais configurados."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host:
        return False
    suffixes = getattr(config, "ALLOWED_QRCODE_HOST_SUFFIXES", ())
    if suffixes:
        return host.endswith(suffixes)
    return any(token in host for token in ("sefaz", "fazenda", "nfce", "nfe", "sat", "cfe"))


def _decode_image_bytes(image_bytes: bytes) -> Optional[np.ndarray]:
    if not image_bytes:
        return None
    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        return None
    return img


def _encode_jpeg(img: np.ndarray, quality: int = 92) -> bytes:
    ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise IngestionError("Falha ao codificar imagem tratada.")
    return buf.tobytes()


def _sharpen(gray: np.ndarray) -> np.ndarray:
    blurred = cv2.GaussianBlur(gray, (0, 0), sigmaX=1.2)
    return cv2.addWeighted(gray, 1.6, blurred, -0.6, 0)


def _adjust_brightness_contrast(gray: np.ndarray, brightness: int = 20, contrast: float = 1.35) -> np.ndarray:
    return cv2.convertScaleAbs(gray, alpha=contrast, beta=brightness)


def _crop_regions(img: np.ndarray) -> list[np.ndarray]:
    """Recorta regiões onde QR Code e chave de acesso costumam aparecer."""
    h, w = img.shape[:2]
    if h < 40 or w < 40:
        return []
    return [
        img[int(h * 0.40) : h, 0:w],                    # metade/parte inferior do cupom
        img[int(h * 0.45) : h, 0 : int(w * 0.70)],        # inferior esquerdo (QR Code / chave NFC-e)
        img[int(h * 0.35) : int(h * 0.85), 0:w],          # faixa central-inferior (chave de 44 dígitos)
        img[0 : int(h * 0.55), 0:w],                    # parte superior
        img[int(h * 0.15) : int(h * 0.85), int(w * 0.15) : int(w * 0.85)],  # zoom/recorte central
    ]


def _decode_qr_from_array(detector: cv2.QRCodeDetector, img: np.ndarray) -> Optional[str]:
    """Tenta decodificar QR Code usando detectAndDecode e detectAndDecodeMulti."""
    try:
        data, _, _ = detector.detectAndDecode(img)
        if data and _is_fiscal_url(data):
            return data.strip()
    except cv2.error:
        pass

    try:
        ok, decoded_info, _, _ = detector.detectAndDecodeMulti(img)
        if ok and decoded_info:
            for candidate in decoded_info:
                if candidate and _is_fiscal_url(candidate):
                    return candidate.strip()
    except cv2.error:
        pass

    return None


def _extract_qrcode_url(image_bytes: bytes) -> Optional[str]:
    """Tenta ler QR Code fiscal aplicando brilho, contraste, nitidez, binarização, zoom e recortes."""
    original = _decode_image_bytes(image_bytes)
    if original is None:
        return None

    detector = cv2.QRCodeDetector()
    gray = cv2.cvtColor(original, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    high_contrast = clahe.apply(gray)
    bright_sharp = _sharpen(_adjust_brightness_contrast(gray, brightness=30, contrast=1.45))
    adaptive = cv2.adaptiveThreshold(
        high_contrast, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 21, 8
    )

    bases: list[np.ndarray] = [original, gray, high_contrast, bright_sharp, adaptive]
    for region in _crop_regions(gray):
        r_clahe = clahe.apply(region)
        r_sharp = _sharpen(_adjust_brightness_contrast(region, brightness=25, contrast=1.4))
        r_adap = cv2.adaptiveThreshold(
            r_clahe, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 21, 8
        )
        bases.extend([region, r_clahe, r_sharp, r_adap])

    for base in bases:
        if base is None or base.size == 0:
            continue
        for scale in (1.0, 1.5, 2.0, 2.5):
            variant = (
                base
                if scale == 1.0
                else cv2.resize(base, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            )
            found = _decode_qr_from_array(detector, variant)
            if found:
                return found

    return None


def _build_enhanced_key_views(image_bytes: bytes) -> list[tuple[bytes, str]]:
    """Gera versões limpas, ampliadas e com brilho/contraste para ler a chave de 44 dígitos."""
    original = _decode_image_bytes(image_bytes)
    if original is None:
        return [(image_bytes, "image/jpeg")]

    gray = cv2.cvtColor(original, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8))
    enhanced = _sharpen(_adjust_brightness_contrast(clahe.apply(gray), brightness=25, contrast=1.4))
    zoomed = cv2.resize(enhanced, None, fx=1.75, fy=1.75, interpolation=cv2.INTER_CUBIC)

    views: list[tuple[bytes, str]] = [
        (_encode_jpeg(zoomed, 92), "image/jpeg"),
    ]

    h, w = enhanced.shape[:2]
    if h >= 60 and w >= 60:
        # Faixa onde a chave de acesso costuma ficar impressa logo acima/próximo do QR Code
        key_band = enhanced[int(h * 0.35) : int(h * 0.85), 0:w]
        if key_band.size > 0:
            key_zoom = cv2.resize(key_band, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
            views.append((_encode_jpeg(key_zoom, 92), "image/jpeg"))

    return views


def _build_enhanced_full_image(image_bytes: bytes) -> tuple[bytes, str]:
    """Melhora brilho, contraste e nitidez da foto completa para o fallback do Gemini Vision."""
    original = _decode_image_bytes(image_bytes)
    if original is None:
        return image_bytes, "image/jpeg"

    gray = cv2.cvtColor(original, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
    clean = _sharpen(_adjust_brightness_contrast(clahe.apply(gray), brightness=20, contrast=1.3))
    clean_bgr = cv2.cvtColor(clean, cv2.COLOR_GRAY2BGR)
    return _encode_jpeg(clean_bgr, 90), "image/jpeg"


def _resolve_address_number(data: ReceiptData) -> Optional[str]:
    """Usa o número impresso; se for inválido, tenta achar o oficial pelo CNPJ (busca web)."""
    number = _valid_number(data.number)
    if number or not data.cnpj:
        return number
    try:
        return gemini_service.lookup_address_number(
            data.cnpj, data.store_name, data.street, data.city
        )
    except GeminiError:
        logger.warning("Não foi possível validar o endereço pelo CNPJ %s", data.cnpj, exc_info=True)
        return None


def _receipt_to_statement(
    data: ReceiptData, card_name: str, qrcode: Optional[str], identifier: Optional[str]
) -> NewStatement:
    total = round(data.total_amount or 0.0, 2)
    if total <= 0:
        raise IngestionError("O valor total extraído é inválido ou zerado.")

    purchase_date = data.purchase_date or _today()
    number = _resolve_address_number(data)

    raw_items = data.items
    if not raw_items and data.is_pos:
        default_desc = (
            f"Compra em {data.store_name.strip()}" if (data.store_name and data.store_name.strip()) else "Compra no cartão"
        )
        items = [
            NewItem(
                purchase_date=purchase_date,
                description=default_desc,
                amount=total,
                city=data.city,
                street=data.street,
                number=number,
            )
        ]
    else:
        if not raw_items:
            raise IngestionError("Nenhum item foi encontrado no documento.")
        items = [
            NewItem(
                purchase_date=purchase_date,
                description=(item.description or "").strip() or "Item sem descrição",
                amount=round(item.amount or 0.0, 2),
                city=data.city,
                street=data.street,
                number=number,
            )
            for item in raw_items
        ]

    resolved_identifier = identifier
    if not resolved_identifier and data.is_pos:
        resolved_identifier = _pos_identifier(data, total, purchase_date)

    return NewStatement(
        card_name=card_name,
        store_name=data.store_name,
        due_date=purchase_date,
        total_amount=total,
        qrcode=qrcode,
        identifier=resolved_identifier,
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
            purchase_date=item.purchase_date or fallback_date,
            description=(item.description or "").strip() or "Sem descrição",
            amount=round(item.amount or 0.0, 2),
            city=item.city,
            street=item.street,
            number=_valid_number(item.number),
            installment=item.installment,
        )
        for item in data.items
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
    """Fatura/boleto em PDF. O hash do arquivo identifica o documento (e evita gastar IA à toa)."""
    identifier = "pdf:" + hashlib.sha256(pdf_bytes).hexdigest()
    if repository.identifier_exists(identifier):
        return IngestionResult("duplicate")
    try:
        data = gemini_service.extract_statement_from_pdf(pdf_bytes)
        statement = _statement_from_pdf(data, identifier)
    except Exception as exc:
        logger.exception("Erro ao ler a fatura em PDF")
        return IngestionResult("failed", error=str(exc), reason=_classify_failure(exc))
    return IngestionResult("success", statement)


def read_qrcode(url: str, owner_id: int) -> IngestionResult:
    """Link de QR Code da SEFAZ. Em caso de falha, o link vai para a fila de reprocessamento."""
    url_key = _access_key_from_url(url)
    if repository.identifier_exists(url_key):
        repository.delete_failed_qrcode(url)
        return IngestionResult("duplicate")

    try:
        page_text = fetch_page_text(url)
        data = gemini_service.extract_receipt_from_text(page_text)
        identifier = url_key or _normalize_access_key(data.access_key)
        if repository.identifier_exists(identifier):
            repository.delete_failed_qrcode(url)
            return IngestionResult("duplicate")
        statement = _receipt_to_statement(data, config.CARD_SEFAZ, qrcode=url, identifier=identifier)
    except Exception as exc:
        logger.exception("Erro ao ler o QR Code")
        reason = _classify_failure(exc)
        if reason != "invalid_data":
            _queue_failure(url, str(exc), owner_id)
        return IngestionResult("failed", error=str(exc), reason=reason)

    repository.delete_failed_qrcode(url)
    return IngestionResult("success", statement)


def _extract_cleaned_access_key(image_bytes: bytes, mime_type: str) -> Optional[str]:
    """Tenta extrair e limpar a chave de 44 dígitos usando versões tratadas/ampliadas da imagem."""
    for view_bytes, view_mime in _build_enhanced_key_views(image_bytes):
        key = gemini_service.extract_access_key_from_image(view_bytes, view_mime)
        cleaned = _normalize_access_key(key)
        if cleaned:
            return cleaned

    fallback_key = gemini_service.extract_access_key_from_image(image_bytes, mime_type)
    return _normalize_access_key(fallback_key)


def read_image(image_bytes: bytes, mime_type: str = "image/jpeg", owner_id: int = 0) -> IngestionResult:
    """Ordem: 1) QR Code tratado/recortado -> 2) Extração/limpeza de chave de 44 dígitos -> 3) Foto tratada."""
    qr_url = _extract_qrcode_url(image_bytes)
    if qr_url:
        return read_qrcode(qr_url, owner_id)

    try:
        access_key = _extract_cleaned_access_key(image_bytes, mime_type)
        if access_key and repository.identifier_exists(access_key):
            return IngestionResult("duplicate")

        enhanced_bytes, enhanced_mime = _build_enhanced_full_image(image_bytes)
        data = gemini_service.extract_receipt_from_image(enhanced_bytes, enhanced_mime)
        identifier = _normalize_access_key(data.access_key) or access_key
        if repository.identifier_exists(identifier):
            return IngestionResult("duplicate")
        statement = _receipt_to_statement(data, config.CARD_WHATSAPP, qrcode=None, identifier=identifier)
    except Exception as exc:
        logger.exception("Erro ao ler a foto do cupom")
        return IngestionResult("failed", error=str(exc), reason=_classify_failure(exc))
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