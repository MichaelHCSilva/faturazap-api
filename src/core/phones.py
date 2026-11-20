#C:\Users\micha\OneDrive\Documentos\FaturaZap\src\core\phones.py
"""Padronização de telefones: o número é o que identifica cada pessoa no WhatsApp."""
import re


def normalize_phone(raw: str) -> str:
    """Devolve só dígitos, com código do país. Ex.: '(41) 99999-9999' -> '5541999999999'.

    Levanta ValueError se não parecer um telefone.
    """
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) in (10, 11):  # número brasileiro sem o código do país
        digits = "55" + digits
    if not 12 <= len(digits) <= 15:
        raise ValueError(f"Telefone inválido: {raw!r}")
    return digits


def phone_variants(normalized: str) -> list[str]:
    """Formas equivalentes do mesmo número.

    Contas antigas de celular brasileiro podem chegar do WhatsApp sem o nono dígito
    (5541 8888-7777 em vez de 5541 9 8888-7777). Procuramos as duas formas.
    """
    variants = [normalized]
    if normalized.startswith("55"):
        if len(normalized) == 13 and normalized[4] == "9":
            variants.append(normalized[:4] + normalized[5:])
        elif len(normalized) == 12:
            variants.append(normalized[:4] + "9" + normalized[4:])
    return variants