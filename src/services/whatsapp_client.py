#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\whatsapp_client.py

"""Cliente da API do WhatsApp (Meta): enviar mensagens e baixar fotos/PDFs recebidos."""
import logging

import requests

from src import config
from src.services import whatsapp_format
from src.services.conversation import Reply

logger = logging.getLogger(__name__)

_TIMEOUT = 15
_DOWNLOAD_TIMEOUT = 30


class WhatsAppError(Exception):
    """Falha ao falar com a API do WhatsApp."""


def is_configured() -> bool:
    return bool(config.WHATSAPP_ACCESS_TOKEN and config.WHATSAPP_PHONE_NUMBER_ID)


def _headers() -> dict:
    return {"Authorization": f"Bearer {config.WHATSAPP_ACCESS_TOKEN}"}


def _url(path: str) -> str:
    return f"https://graph.facebook.com/{config.WHATSAPP_API_VERSION}/{path}"


def send(to: str, payload: dict) -> None:
    """Envia uma mensagem já montada (texto ou interativa)."""
    body = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to, **payload}
    try:
        response = requests.post(
            _url(f"{config.WHATSAPP_PHONE_NUMBER_ID}/messages"),
            json=body,
            headers=_headers(),
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise WhatsAppError(f"Falha de rede ao enviar mensagem: {exc}") from exc
    if not response.ok:
        raise WhatsAppError(f"A Meta recusou a mensagem ({response.status_code}): {response.text[:300]}")


def send_text(to: str, text: str) -> None:
    send(to, {"type": "text", "text": {"body": text}})


def send_reply(to: str, reply: Reply) -> None:
    """Envia a resposta da conversa (tabela vira texto, opções viram botões ou lista)."""
    for payload in whatsapp_format.to_payloads(reply):
        send(to, payload)


def download_media(media_id: str) -> tuple[bytes, str]:
    """Baixa uma foto ou PDF recebido. Devolve (conteúdo, tipo do arquivo)."""
    try:
        info = requests.get(_url(media_id), headers=_headers(), timeout=_TIMEOUT)
        info.raise_for_status()
        data = info.json()
        file_response = requests.get(data["url"], headers=_headers(), timeout=_DOWNLOAD_TIMEOUT)
        file_response.raise_for_status()
    except (requests.RequestException, KeyError, ValueError) as exc:
        raise WhatsAppError(f"Não foi possível baixar o arquivo do WhatsApp: {exc}") from exc

    if len(file_response.content) > config.MAX_UPLOAD_BYTES:
        raise WhatsAppError("O arquivo enviado é grande demais.")
    return file_response.content, data.get("mime_type", "")