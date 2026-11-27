#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\gemini_service.py
"""Todas as chamadas ao Gemini ficam aqui (PDF, link da SEFAZ, comprovante de maquininha e divisão da conversa)."""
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


_LINK_RULES = """
Você está lendo a página ou o conteúdo oficial de uma Nota Fiscal de Consumidor Eletrônica (NFC-e) da SEFAZ.
Extraia os dados com fidelidade absoluta ao que consta na nota, sem resumir, sem pular linhas e sem inventar nada.
Regras obrigatórias:
- Preencha os campos do schema usando exclusivamente o que constar na nota; o que não existir fica null.
- Liste todos os itens da nota, do primeiro ao último, sem cortar ou condensar.
- Em cada item, preserve descrição, quantidade, unidade, valor unitário e valor total tal como aparecem.
- Não embuta nem distribua descontos no valor do item; se houver desconto de item, registre em discount.
- total_amount deve refletir o valor final a pagar da nota.
- Preencha access_key com os 44 dígitos da chave de acesso quando presentes.
""".strip()

_POS_RULES = """
Você está analisando a foto de um comprovante de pagamento de maquininha de cartão (POS / TEF).
A imagem pode estar inclinada, de lado, de cabeça para baixo, com pouca luz, sombra, reflexo ou recorte parcial.
Regras:
- Marque is_pos como true quando o documento for um comprovante de maquininha/cartão.
- Se for um cupom fiscal (NFC-e) e não um comprovante de maquininha: is_pos false, preencha somente access_key
  com os 44 dígitos impressos (se algum dígito estiver duvidoso ou cortado, deixe null) e não leia itens nem valores.
- Extraia estabelecimento (store_name), CNPJ se houver, data/hora (purchase_date) e valor total pago (total_amount).
- Gere um item principal com description "Compra em <estabelecimento>" (ou "Compra no cartão" se o nome não aparecer)
  e valor igual ao valor pago.
- Use apenas informações visíveis e legíveis; nunca invente nem chute números. O que não constar fica null.
- Marque is_legible como false só se o valor pago estiver ilegível ou ausente, e is_complete como false só se
  faltar informação essencial para entender a compra.
- Se is_legible ou is_complete for false, escreva em guidance uma orientação curta e profissional, em português,
  sobre como melhorar a foto. Caso contrário, guidance fica null.
""".strip()

_STATEMENT_RULES = """
Leia esta fatura de cartão, extrato ou boleto e extraia os dados com fidelidade ao documento, gerando uma entrada por lançamento/compra.
A página pode ter várias colunas, textos em ângulo, tabelas longas ou digitalização imperfeita.
Use somente o que constar no documento; o que não existir fica null. Nunca invente valores.
""".strip()

_SPLIT_RULES = """
Divida as compras de um cupom entre pessoas da mesma família, conforme a instrução do usuário.
A instrução pode vir em linguagem coloquial, abreviada, com gírias, erros de digitação ou referências indiretas.
Pessoas válidas (use exatamente estes nomes): {people}
Quem escreve: {owner} ("eu", "meu", "minha", "meus", "minhas" referem-se a {owner}).

Itens:
{items}

Divisão atual: {current}

Instrução: "{instruction}"

Devolva todos os itens com os nomes de quem os divide. Mantenha intacto o que a instrução não alterar.
O usuário pode referenciar o item pelo número, pelo nome exato ou por termo aproximado.
Se houver ambiguidade real ou referência a pessoa fora da lista válida, preencha unclear com uma pergunta curta e objetiva.
""".strip()


@lru_cache(maxsize=1)
def _client() -> genai.Client:
    return genai.Client(http_options={"api_version": config.GEMINI_API_VERSION})


def _generate(contents: list, thinking: bool = False, **gen_config) -> types.GenerateContentResponse:
    """Chama o Gemini. Em 429 com fallback configurado, troca de modelo na hora; em 5xx tenta de novo."""
    last_error: Exception | None = None
    models = (config.GEMINI_MODEL, *config.GEMINI_FALLBACK_MODELS)
    for idx, model in enumerate(models):
        has_next_model = idx < len(models) - 1
        for attempt in range(config.GEMINI_MAX_ATTEMPTS):
            try:
                return _client().models.generate_content(
                    model=model,
                    contents=contents,
                    config=types.GenerateContentConfig(
                        temperature=0.0,
                        # 0 = rápido e barato; -1 = o modelo decide quanto pensar
                        thinking_config=types.ThinkingConfig(thinking_budget=-1 if thinking else 0),
                        **gen_config,
                    ),
                )
            except APIError as exc:
                if exc.code not in _RETRYABLE_CODES:
                    raise GeminiError(f"Falha ao chamar o Gemini: {exc}") from exc
                last_error = exc
                logger.warning("Gemini %s indisponível (%s), tentativa %d", model, exc.code, attempt + 1)
                if exc.code == 429 and has_next_model:
                    break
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


def extract_pos_from_image(image_bytes: bytes, mime_type: str = "image/jpeg") -> ReceiptData:
    """Lê a foto de um comprovante de maquininha (único documento lido pela foto, pois não tem QR Code)."""
    image = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
    return _structured([image, _POS_RULES], ReceiptData)


def extract_statement_from_pdf(pdf_bytes: bytes) -> StatementData:
    """Lê a fatura em PDF direto (o Gemini aceita PDF nativo, inclusive escaneado)."""
    pdf = types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf")
    return _structured([pdf, _STATEMENT_RULES], StatementData)


def extract_receipt_from_url(url: str, thorough: bool = False) -> ReceiptData:
    """O próprio Gemini abre o link do QR Code (url_context) e extrai o cupom oficial."""
    prompt = (
        f"{_LINK_RULES}\n\nAbra este link da NFC-e e leia a nota completa: {url}\n"
        f"Responda somente com um JSON válido neste schema, sem texto extra ou markdown:\n"
        f"{ReceiptData.model_json_schema()}"
    )
    response = _generate([prompt], thinking=thorough, tools=[types.Tool(url_context=types.UrlContext())])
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