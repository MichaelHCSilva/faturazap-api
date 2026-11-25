#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\gemini_service.py
"""Todas as chamadas ao Gemini ficam aqui (PDF, link da SEFAZ, foto e divisão da conversa)."""
import logging
import re
import time
from functools import lru_cache
from typing import TypeVar

from google import genai
from google.genai import types
from google.genai.errors import APIError
from pydantic import BaseModel, ValidationError

from src import config
from src.core.models import ReceiptData, SplitData, StatementData

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_RETRYABLE_CODES = {429, 500, 502, 503, 504}


class GeminiError(Exception):
    """Falha na chamada ao Gemini ou resposta fora do formato esperado."""


# Prompts curtos: a IA lê o documento e preenche o schema sozinha. Sem exemplos de valores
# (o modelo copia exemplos) e sem lista de campos (o schema já descreve tudo).
_RECEIPT_RULES = """
Leia este cupom fiscal brasileiro (NFC-e) ou comprovante de maquininha e extraia os dados.
Use somente o que está no documento; o que não constar fica null. Nunca invente nem copie valores.
Liste somente itens e valores que estejam claramente legíveis. Nunca adivinhe nem complete nomes ou
valores borrados, apagados ou cortados: nesse caso, não liste o item.
Nunca crie item para cobrir diferença de valor nem para representar partes que não aparecem.
Marque is_complete como false se a imagem estiver cortada ou faltarem itens; marque como true somente
quando o cupom aparece inteiro, do início até o total.
Marque is_legible como false se algum texto estiver borrado, escuro, com reflexo ou difícil de ler.
Quando is_complete ou is_legible for false, escreva em guidance, em português e em uma ou duas frases
curtas, o que está ruim na imagem e o que a pessoa deve enviar para melhorar. Caso contrário, guidance fica null.
O total é o valor final pago/a pagar escrito no documento. Se houver desconto, acréscimo ou taxa,
ajuste os valores dos itens proporcionalmente para somarem o total.
Comprovante de maquininha sem lista de produtos: marque is_pos e gere um único item com o valor total.
""".strip()

_STATEMENT_RULES = """
Leia esta fatura de cartão ou boleto e extraia os dados, com uma entrada por compra.
Use somente o que está no documento; o que não constar fica null. Nunca invente valores.
""".strip()

_SPLIT_RULES = """
Divida as compras de um cupom entre pessoas da mesma família, conforme a instrução do usuário.
Pessoas válidas (use exatamente estes nomes): {people}
Quem escreve: {owner} ("eu", "meu" e "minha" significam {owner}).

Itens:
{items}

Divisão atual: {current}

Instrução: "{instruction}"

Devolva todos os itens com os nomes de quem os divide. Mantenha o que a instrução não alterar.
O usuário pode citar o item pelo número ou pelo nome aproximado.
Se algo for ambíguo ou citar alguém fora da lista, preencha unclear com uma pergunta curta.
""".strip()


@lru_cache(maxsize=1)
def _client() -> genai.Client:
    return genai.Client(http_options={"api_version": config.GEMINI_API_VERSION})


def _generate(contents: list, thinking: bool = False, **gen_config) -> types.GenerateContentResponse:
    """Chama o Gemini. Em 429/5xx tenta de novo e depois passa para o próximo modelo."""
    last_error: Exception | None = None
    for model in (config.GEMINI_MODEL, *config.GEMINI_FALLBACK_MODELS):
        for attempt in range(config.GEMINI_MAX_ATTEMPTS):
            try:
                return _client().models.generate_content(
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        temperature=0.0,
                        # 0 = rápido; -1 = o modelo decide quanto pensar (leitura mais completa)
                        thinking_config=types.ThinkingConfig(thinking_budget=-1 if thinking else 0),
                        **gen_config,
                    ),
                )
            except APIError as exc:
                if exc.code not in _RETRYABLE_CODES:
                    raise GeminiError(f"Falha ao chamar o Gemini: {exc}") from exc
                last_error = exc
                logger.warning("Gemini %s indisponível (%s), tentativa %d", model, exc.code, attempt + 1)
                if attempt < config.GEMINI_MAX_ATTEMPTS - 1:
                    time.sleep(config.GEMINI_RETRY_DELAY_SECONDS)
            except Exception as exc:
                raise GeminiError(f"Falha ao chamar o Gemini: {exc}") from exc
    raise GeminiError(f"Gemini indisponível em todos os modelos: {last_error}") from last_error


def _structured(contents: list, schema: type[T], thinking: bool = False) -> T:
    """Pede JSON validado pelo schema e devolve o objeto tipado."""
    response = _generate(
        contents, thinking=thinking, response_mime_type="application/json", response_schema=schema
    )
    parsed = response.parsed
    if not isinstance(parsed, schema):
        raise GeminiError("O Gemini devolveu uma resposta fora do formato esperado.")
    return parsed


def extract_receipt_from_image(
    image_bytes: bytes, mime_type: str = "image/jpeg", thorough: bool = False
) -> ReceiptData:
    """Lê a foto do cupom ou comprovante com o Gemini Vision (thorough = relê com raciocínio ativado)."""
    image = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
    return _structured([image, _RECEIPT_RULES], ReceiptData, thinking=thorough)


def extract_statement_from_pdf(pdf_bytes: bytes) -> StatementData:
    """Lê a fatura em PDF direto (o Gemini aceita PDF nativo, inclusive escaneado)."""
    pdf = types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf")
    return _structured([pdf, _STATEMENT_RULES], StatementData)


def extract_receipt_from_url(url: str) -> ReceiptData:
    """O próprio Gemini abre o link do QR Code (url_context) e extrai o cupom."""
    prompt = (
        f"{_RECEIPT_RULES}\n\nAbra este link da NFC-e e leia o cupom: {url}\n"
        f"Responda somente com um JSON neste schema, sem texto extra:\n"
        f"{ReceiptData.model_json_schema()}"
    )
    response = _generate([prompt], tools=[types.Tool(url_context=types.UrlContext())])
    match = re.search(r"\{.*\}", response.text or "", re.DOTALL)
    if not match:
        raise GeminiError("O Gemini não conseguiu ler o conteúdo do link.")
    try:
        return ReceiptData.model_validate_json(match.group())
    except ValidationError as exc:
        raise GeminiError(f"Resposta do Gemini fora do formato esperado: {exc}") from exc


def parse_split(
    instruction: str,
    items: list[str],
    people: list[str],
    owner: str,
    current: dict[int, list[str]] | None = None,
) -> SplitData:
    """Transforma a frase do usuário na divisão de cada item entre as pessoas."""
    prompt = _SPLIT_RULES.format(
        people=", ".join(people),
        owner=owner,
        items="\n".join(f"{i}. {desc}" for i, desc in enumerate(items, 1)),
        current="; ".join(f"item {i}: {', '.join(names)}" for i, names in current.items()) if current else "nenhuma",
        instruction=instruction.replace('"', "'"),
    )
    return _structured([prompt], SplitData)