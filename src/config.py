#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\config.py
"""Configurações centrais do FaturaZap."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Pasta dos dados (banco e uploads). Pode ser trocada pela variável FATURAZAP_DATA_DIR,
# o que permite guardar o banco fora de pastas sincronizadas (OneDrive) ou de /mnt/c no WSL.
DATA_DIR = Path(os.getenv("FATURAZAP_DATA_DIR", BASE_DIR / "data"))
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "faturazap.db"

# Gemini (a chave é lida da variável de ambiente GEMINI_API_KEY ou GOOGLE_API_KEY)
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
GEMINI_API_VERSION = "v1beta"
# Quando o modelo principal está sobrecarregado (erro 503/429), tenta de novo e depois usa estes.
GEMINI_FALLBACK_MODELS = tuple(
    m.strip() for m in os.getenv("GEMINI_FALLBACK_MODELS", "gemini-2.5-flash-lite").split(",") if m.strip()
)
GEMINI_MAX_ATTEMPTS = max(1, int(os.getenv("GEMINI_MAX_ATTEMPTS", "2")))  # por modelo
GEMINI_RETRY_DELAY_SECONDS = float(os.getenv("GEMINI_RETRY_DELAY_SECONDS", "2"))

# Só aceita links de domínios fiscais (evita que o webhook seja usado para acessar URLs arbitrárias).
ALLOWED_QRCODE_HOST_SUFFIXES = (".gov.br",)

# Endereço de consulta da nota só pela chave de 44 dígitos, com {access_key} no lugar da chave.
# Deixe vazio se a SEFAZ não tiver um link público assim (o QR Code continua funcionando).
SEFAZ_KEY_URL_TEMPLATE = os.getenv("SEFAZ_KEY_URL_TEMPLATE", "")

# API
MAX_UPLOAD_BYTES = 20 * 1024 * 1024

# Documentos lidos e ainda não confirmados (guardados em rascunho no banco) expiram depois disto.
DRAFT_TTL_SECONDS = 24 * 60 * 60

# WhatsApp oficial (API da Meta). Sem token e id do número, o canal fica desligado.
WHATSAPP_VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "faturazap")
WHATSAPP_ACCESS_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN", "EAAQaeC2ZARQ8BTIQ5Rtk62HNx6HyLAbZAk83vBqHKiydIwYPwQXJbpGw6kIx7lQxEVoYORK3Y0ZAFFyGjrqT2pibA9nzYJBGj6E9JTYWWRVfjlhFlyxVpv8GG1L3ru5yn6svUXCVDAfh9xhuQBHTtJegG8EQmBdan8BXZAOH6bZCsKHZATOY4dseJrmf4lviv2tQZDZD")
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "1340096099198453")
WHATSAPP_APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "6251f6d9f94ad47681dce944ddec854f")  # valida a assinatura das mensagens
WHATSAPP_API_VERSION = os.getenv("WHATSAPP_API_VERSION", "v25.0")  # confira a versão atual no painel da Meta

# Protege as rotas de administração (cadastro de pessoas, reprocessamento). Sem token, ficam bloqueadas.
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")

# Nomes das "origens" usadas na tabela cards
CARD_SEFAZ = "Cupom Fiscal / SEFAZ"
CARD_WHATSAPP = "Cupom Fiscal / WhatsApp"