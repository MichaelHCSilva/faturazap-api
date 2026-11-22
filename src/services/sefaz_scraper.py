#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\sefaz_scraper.py
"""Download e limpeza da página da NFC-e na SEFAZ."""
import re
from typing import Optional
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from src import config


class ScraperError(Exception):
    """Não foi possível obter o conteúdo do cupom."""


def normalize_access_key(value: Optional[str]) -> Optional[str]:
    """Extrai e valida uma chave de acesso de NFC-e/NF-e com 44 dígitos numéricos."""
    digits = re.sub(r"\D", "", value or "")
    return digits if len(digits) == 44 else None


def _validate_url(url: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host.endswith(config.ALLOWED_QRCODE_HOST_SUFFIXES):
        raise ScraperError("Link fora dos domínios fiscais permitidos.")


def fetch_page_text(url: str) -> str:
    """Baixa a página do cupom e devolve só o texto visível."""
    _validate_url(url)
    try:
        response = requests.get(
            url,
            headers={"User-Agent": config.SEFAZ_USER_AGENT},
            timeout=config.SEFAZ_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise ScraperError(f"Falha ao acessar a SEFAZ: {exc}") from exc

    soup = BeautifulSoup(response.text, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()

    text = soup.get_text(separator="\n", strip=True)
    if not text:
        raise ScraperError("A página da SEFAZ veio vazia.")
    return text[: config.MAX_PAGE_TEXT_CHARS]


def fetch_page_text_by_access_key(access_key: str) -> str:
    """Tenta buscar a página da NFC-e usando apenas a chave de 44 dígitos.

    Usa `config.SEFAZ_KEY_URL_TEMPLATE` (ex.: `https://.../nfce/consulta?p={access_key}`)
    quando configurado. Se não estiver configurado, levanta ScraperError para cair no fallback.
    """
    clean_key = normalize_access_key(access_key)
    if not clean_key:
        raise ScraperError("Chave de acesso inválida (precisa ter 44 dígitos).")

    template = getattr(config, "SEFAZ_KEY_URL_TEMPLATE", None)
    if not template:
        raise ScraperError("Consulta direta por chave de acesso não configurada.")

    url = template.format(access_key=clean_key)
    return fetch_page_text(url)