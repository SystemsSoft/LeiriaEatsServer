# Arquivo: core/totp.py
"""Códigos de 6 dígitos que mudam a cada 30 s (TOTP, RFC 6238) — o segundo fator do painel /admin.

Compatível com Google Authenticator, 1Password, Authy, etc. Só stdlib. O segredo (base32) é gerado
por scripts/criar_admin.py e guardado em admins.totp_secret.
"""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from typing import Optional
from urllib.parse import quote

PASSO_SEGUNDOS = 30
DIGITOS = 6


def gerar_segredo() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _codigo(segredo: str, passo: int) -> str:
    chave = base64.b32decode(segredo + "=" * (-len(segredo) % 8), casefold=True)
    digest = hmac.new(chave, struct.pack(">Q", passo), hashlib.sha1).digest()
    deslocamento = digest[-1] & 0x0F
    numero = struct.unpack(">I", digest[deslocamento:deslocamento + 4])[0] & 0x7FFFFFFF
    return str(numero % 10 ** DIGITOS).zfill(DIGITOS)


def passo_atual(agora: Optional[float] = None) -> int:
    return int((agora if agora is not None else time.time()) // PASSO_SEGUNDOS)


def codigo_atual(segredo: str, agora: Optional[float] = None) -> str:
    return _codigo(segredo, passo_atual(agora))


def verificar(segredo: str, codigo: str, ultimo_passo_usado: int = 0, agora: Optional[float] = None) -> Optional[int]:
    """Passo em que `codigo` é válido (aceita 1 passo de desvio do relógio), ou None.
    Recusa passos já usados (<= ultimo_passo_usado): cada código só entra uma vez."""
    codigo = (codigo or "").strip().replace(" ", "")
    if not segredo or len(codigo) != DIGITOS or not codigo.isdigit():
        return None
    atual = passo_atual(agora)
    for passo in (atual - 1, atual, atual + 1):
        if passo > ultimo_passo_usado and hmac.compare_digest(_codigo(segredo, passo), codigo):
            return passo
    return None


def uri_para_app(segredo: str, login: str, emissor: str = "Koma Admin") -> str:
    """otpauth:// para colar ou converter em QR na app de autenticação."""
    return (f"otpauth://totp/{quote(emissor)}:{quote(login)}?secret={segredo}"
            f"&issuer={quote(emissor)}&digits={DIGITOS}&period={PASSO_SEGUNDOS}")
