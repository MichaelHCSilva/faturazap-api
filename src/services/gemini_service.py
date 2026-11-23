#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\services\gemini_service.py
"""Todas as chamadas ao Gemini ficam aqui (PDF, texto da SEFAZ, foto e busca de endereço)."""
import logging
import re
from functools import lru_cache
from typing import Optional, TypeVar

from google import genai
from google.genai import types
from google.genai.errors import ServerError
from pydantic import BaseModel
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from src import config
from src.core.models import ReceiptData, StatementData

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

class GeminiError(Exception):
    """Falha na chamada ao Gemini ou resposta fora do formato esperado."""

_RECEIPT_RULES = """
Extraia os dados de uma Nota Fiscal de Consumidor Eletrônica (NFC-e) brasileira ou comprovante de maquininha (POS)
a partir da foto ou texto.
A imagem pode ter sido ampliada, recortada ou ter brilho/contraste ajustado, e pode conter papel térmico gasto,
reflexo, pouca luz ou mostrar apenas parte do cupom.
Seja direto e preciso: extraia apenas o que estiver visível/presente, sem inventar valores.

Comprovante de maquininha (POS / cartão / "VIA CLIENTE" sem lista de produtos):
- Marque `is_pos: true` quando for comprovante de pagamento de maquininha (ex.: Cielo, Rede, Stone, Getnet, PagSeguro, Itaú/laranjinha) sem lista discriminada de itens no comprovante.
- Se `is_pos` for true e não houver itens discriminados na imagem/texto, gere exatamente 1 item em `items` com `description` no formato "Compra em <store_name>" (ou "Compra no cartão" se não houver nome de loja) e `amount` igual a `total_amount`.
- Se `is_pos` for true e houver itens visíveis ou informados, extraia/monte os itens e ajuste proporcionalmente os `amount` para que a soma bata exatamente com `total_amount`.

Tratamento de descontos, acréscimos e totais:
- Identifique descontos gerais, descontos por item, fidelidade/clube, taxas de serviço/entrega ou acréscimos.
- Se houver desconto no cupom/nota e os itens vierem com valor bruto antes do desconto, distribua/aplique o desconto proporcionalmente nos valores (`amount`) dos itens para que a soma dos itens corresponda ao valor líquido (`total_amount`) pago/a pagar, sem inventar itens inexistentes.
- Se o desconto já estiver aplicado em cada item ou não houver desconto, mantenha os valores exatos do cupom/nota.
- `total_amount` deve ser o valor líquido final a pagar / pago (ex.: 942.12). Se não constar, use null.

Regras dos campos:
- store_name: nome do estabelecimento (null se não constar).
- cnpj: CNPJ do estabelecimento, somente dígitos (null se não constar).
- purchase_date: data da compra no formato DD/MM/AAAA (null se não constar).
- access_key: Chave de Acesso de 44 dígitos, somente dígitos (remova espaços, pontos ou quebras de linha; retorne null se não constar ou não tiver 44 dígitos legíveis).
- city, street: cidade e logradouro do estabelecimento (null se não constar).
- number: número do endereço exatamente como impresso; null se for "0", "S/N" ou ausente.
- total_amount: valor total a pagar / pago em número decimal (ex.: 942.12); null se não constar.
- is_pos: true se for comprovante de maquininha de cartão sem lista de itens; false caso contrário.
- items: itens visíveis no cupom; `description` é o nome limpo do produto (sem o nome do mercado) e `amount` o valor decimal do item já considerando eventuais descontos/acréscimos. Não invente itens fora do que aparece.
""".strip()

_STATEMENT_RULES = """
Analise esta fatura de cartão de crédito (ou boleto) em PDF e extraia os dados.
Regras:
- card_name: nome do banco ou cartão (ex.: Banco do Brasil, Carrefour, Senff).
- due_date: data de vencimento no formato DD/MM/AAAA.
- total_amount: valor total da fatura.
- barcode: código de barras ou linha digitável, se houver.
- pix_payload: payload do Pix (copia e cola), se houver.
- items: uma entrada por compra detalhada, com purchase_date (DD/MM/AAAA), description
  (nome do estabelecimento), city, street, number (quando constarem), amount e
  installment (ex.: "1/3"; null se for compra à vista).
Use null para o que não constar no documento. Não invente valores.
""".strip()

_ACCESS_KEY_PROMPT = """
Localize na imagem a Chave de Acesso de 44 dígitos numéricos de uma NFC-e/NF-e brasileira
(geralmente exibida em blocos de 4 dígitos ou em sequência).
Responda SOMENTE com os 44 dígitos contínuos, sem espaços ou texto extra.
Se não houver uma chave completa de 44 dígitos legível, responda NAO_ENCONTRADA.
""".strip()


@lru_cache(maxsize=1)
def _client() -> genai.Client:
    return genai.Client(http_options={"api_version": config.GEMINI_API_VERSION})


@retry(
    retry=retry_if_exception_type((ServerError, GeminiError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    reraise=True,
)
def _extract(contents: list, schema: type[T]) -> T:
    """Chama o Gemini pedindo JSON validado pelo schema e devolve o objeto já tipado."""
    try:
        response = _client().models.generate_content(
            model=config.GEMINI_MODEL,
            contents=contents,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=schema,
                temperature=0.0,
            ),
        )
    except ServerError as exc:
        logger.warning(f"Gemini indisponível (503), tentando novamente... Erro: {exc}")
        raise
    except Exception as exc:
        raise GeminiError(f"Falha ao chamar o Gemini: {exc}") from exc

    parsed = response.parsed
    if not isinstance(parsed, schema):
        raise GeminiError("O Gemini devolveu uma resposta fora do formato esperado.")
    return parsed


def extract_receipt_from_text(page_text: str) -> ReceiptData:
    """Interpreta o texto bruto da página da NFC-e na SEFAZ."""
    return _extract([_RECEIPT_RULES, f"TEXTO DA NOTA FISCAL:\n{page_text}"], ReceiptData)


def extract_receipt_from_image(image_bytes: bytes, mime_type: str = "image/jpeg") -> ReceiptData:
    """Lê a foto tratada do cupom ou comprovante com o Gemini Vision."""
    image = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
    return _extract([image, _RECEIPT_RULES], ReceiptData)


@retry(
    retry=retry_if_exception_type((ServerError, GeminiError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    reraise=True,
)
def extract_access_key_from_image(image_bytes: bytes, mime_type: str = "image/jpeg") -> Optional[str]:
    """Extrai apenas a chave de acesso de 44 dígitos da imagem, se visível."""
    image = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
    try:
        response = _client().models.generate_content(
            model=config.GEMINI_MODEL,
            contents=[image, _ACCESS_KEY_PROMPT],
            config=types.GenerateContentConfig(temperature=0.0),
        )
    except ServerError as exc:
        logger.warning(f"Gemini indisponível na leitura da chave (503), tentando novamente... Erro: {exc}")
        raise
    except Exception as exc:
        raise GeminiError(f"Falha ao ler a chave de acesso na imagem: {exc}") from exc

    digits = re.sub(r"\D", "", response.text or "")
    return digits if len(digits) == 44 else None


def extract_statement_from_pdf(pdf_bytes: bytes) -> StatementData:
    """Lê a fatura em PDF diretamente (o Gemini aceita PDF nativo, inclusive escaneado)."""
    pdf = types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf")
    return _extract([pdf, _STATEMENT_RULES], StatementData)


@retry(
    retry=retry_if_exception_type((ServerError, GeminiError)),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    reraise=True,
)
def lookup_address_number(
    cnpj: str, store_name: Optional[str], street: Optional[str], city: Optional[str]
) -> Optional[str]:
    """Busca na web o número oficial do endereço a partir do CNPJ. Retorna None se não achar."""
    prompt = (
        f"Use a busca na web para descobrir o número do endereço oficial do estabelecimento "
        f"com CNPJ {cnpj} (nome: {store_name or 'desconhecido'}; rua: {street or 'desconhecida'}; "
        f"cidade: {city or 'desconhecida'}). Responda SOMENTE com o número, apenas dígitos. "
        f"Se não encontrar com segurança, responda NAO_ENCONTRADO."
    )
    try:
        response = _client().models.generate_content(
            model=config.GEMINI_MODEL,
            contents=prompt,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.0,
            ),
        )
    except ServerError as exc:
        logger.warning(f"Gemini indisponível na busca de endereço (503), tentando novamente... Erro: {exc}")
        raise
    except Exception as exc:
        raise GeminiError(f"Falha na busca do endereço: {exc}") from exc

    answer = re.sub(r"\W", "", response.text or "")
    if answer.isdigit() and int(answer) > 0:
        return answer
    return None