# Arquivo: core/acesso.py
"""Tokens de acesso das apps (revisão de segurança de 02/12/2026).

Antes, o /login devolvia só o id/gid e cada rota confiava no gid do URL: como o gid do restaurante é
público (lista /restaurants), qualquer pessoa podia abrir o painel Stripe, ver finanças, mexer no
cardápio ou aceitar/recusar pedidos de outro restaurante. Agora:

- /login (restaurante) e /drivers/login devolvem um token; /clientes/registo dá um ao cliente da app.
- As apps enviam-no em `Authorization: Bearer <token>`.
- Cada rota confere que o dono do recurso é quem está no token (`exigir_restaurante`, etc.).

Formato do token: `<corpo>.<assinatura>`, corpo = JSON {t: tipo, s: sujeito, v: versão, e: expira}
em base64url, assinado com HMAC-SHA256 e o AUTH_SECRET do .env (sem tabela de sessões). A versão
de restaurante/estafeta deriva da senha guardada: mudar a senha invalida os tokens antigos.

Transição: as apps já publicadas não enviam token. Enquanto AUTH_OBRIGATORIA_<TIPO> estiver
desligada, um pedido SEM token passa (fica registado no log); um token inválido ou de outro dono
é recusado sempre. Ligar a flag quando as apps novas estiverem nas mãos de todos.
"""
import base64
import hashlib
import hmac
import json
import os
import time
from typing import Optional

from fastapi import HTTPException

RESTAURANTE = "restaurante"
ESTAFETA = "estafeta"
CLIENTE = "cliente"
ADMIN = "admin"  # painel do CTO (/admin): sempre obrigatório, sem transição

# cliente: token do aparelho, sem prazo; admin: 12 h (um dia de trabalho, depois volta a pedir o 2FA)
_VALIDADE_DIAS = {RESTAURANTE: 30, ESTAFETA: 30, CLIENTE: None, ADMIN: 0.5}


def _segredo() -> bytes:
    return os.getenv("AUTH_SECRET", "").strip().encode()


def obrigatoria(tipo: str) -> bool:
    """AUTH_OBRIGATORIA_RESTAURANTE / _ESTAFETA / _CLIENTE (padrão: desligada, ver Transição)."""
    return os.getenv(f"AUTH_OBRIGATORIA_{tipo.upper()}", "false").strip().lower() == "true"


def _b64(dados: bytes) -> str:
    return base64.urlsafe_b64encode(dados).rstrip(b"=").decode()


def _de_b64(texto: str) -> bytes:
    return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))


def versao_da_senha(senha_guardada: Optional[str]) -> str:
    """Impressão curta da senha guardada (o hash): muda quando a senha muda. Não revela a senha."""
    return hmac.new(_segredo(), (senha_guardada or "").encode(), hashlib.sha256).hexdigest()[:12]


def emitir(tipo: str, sujeito: str, versao: str = "") -> Optional[str]:
    """Token para `sujeito` (gid do restaurante/estafeta, user_id do cliente); None sem AUTH_SECRET."""
    segredo = _segredo()
    if not segredo:
        print("⚠️ AUTH_SECRET não está no .env — não é possível emitir tokens de acesso.")
        return None
    dias = _VALIDADE_DIAS.get(tipo)
    corpo = {"t": tipo, "s": sujeito, "v": versao, "e": int(time.time() + dias * 86400) if dias else 0}
    corpo_b64 = _b64(json.dumps(corpo, separators=(",", ":")).encode())
    assinatura = _b64(hmac.new(segredo, corpo_b64.encode(), hashlib.sha256).digest())
    return f"{corpo_b64}.{assinatura}"


def ler(token: Optional[str]) -> Optional[dict]:
    """Corpo do token se a assinatura e o prazo forem válidos; senão None."""
    segredo = _segredo()
    if not segredo or not token or token.count(".") != 1:
        return None
    corpo_b64, assinatura = token.split(".")
    esperada = _b64(hmac.new(segredo, corpo_b64.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(assinatura, esperada):
        return None
    try:
        corpo = json.loads(_de_b64(corpo_b64))
    except (ValueError, json.JSONDecodeError):
        return None
    if corpo.get("e") and corpo["e"] < time.time():
        return None
    return corpo


def token_do_cabecalho(authorization) -> Optional[str]:
    """"Bearer xyz" -> "xyz". Aceita o objeto Header(None) quando a rota é chamada como função."""
    if not isinstance(authorization, str):
        return None
    partes = authorization.strip().split(" ", 1)
    if len(partes) == 2 and partes[0].lower() == "bearer" and partes[1].strip():
        return partes[1].strip()
    return None


def _exigir(tipo: str, sujeito: str, authorization, contexto: str, versao_atual: Optional[str] = None) -> bool:
    """Confere o token contra o dono esperado. True se veio um token válido deste dono; False se não
    veio token e a transição ainda o permite. Lança 401/403 nos outros casos."""
    token = token_do_cabecalho(authorization)
    if token is None:
        if obrigatoria(tipo):
            raise HTTPException(status_code=401, detail="Sessão em falta. Entre de novo na app.")
        print(f"⚠️ [Acesso] {contexto}: pedido sem token ({tipo} {sujeito}) — aceite durante a transição")
        return False
    corpo = ler(token)
    if corpo is None:
        raise HTTPException(status_code=401, detail="Sessão expirada ou inválida. Entre de novo na app.")
    if corpo.get("t") != tipo or str(corpo.get("s")) != str(sujeito):
        print(f"🚫 [Acesso] {contexto}: token de {corpo.get('t')} {corpo.get('s')} para {tipo} {sujeito}")
        raise HTTPException(status_code=403, detail="Sem permissão para este recurso.")
    if versao_atual is not None and corpo.get("v") != versao_atual:
        raise HTTPException(status_code=401, detail="A senha mudou. Entre de novo na app.")
    return True


def exigir_restaurante(restaurante, authorization, contexto: str) -> bool:
    """`restaurante` é o RestaurantDB dono do recurso (o chamador já tratou o 404). None (sub-pedido de
    um restaurante que já não existe): ninguém é dono — com token 403, sem token a regra da transição."""
    if restaurante is None:
        return _exigir(RESTAURANTE, "?", authorization, contexto)
    return _exigir(RESTAURANTE, restaurante.gid, authorization, contexto, versao_da_senha(restaurante.password))


def exigir_algum_restaurante(authorization, db, contexto: str) -> bool:
    """Para rotas sem restaurante no URL (upload de imagem): basta ser um restaurante com sessão."""
    corpo = quem(authorization)
    if token_do_cabecalho(authorization) is None or corpo is None or corpo.get("t") != RESTAURANTE:
        # sem token (transição), token inválido ou de outro tipo: a regra geral decide
        return _exigir(RESTAURANTE, "?", authorization, contexto)
    from core.sql_models import RestaurantDB  # import tardio: este módulo não depende da base
    restaurante = db.query(RestaurantDB).filter(RestaurantDB.gid == corpo.get("s")).first()
    if restaurante is None:
        raise HTTPException(status_code=401, detail="Sessão inválida. Entre de novo na app.")
    return exigir_restaurante(restaurante, authorization, contexto)


def exigir_estafeta(estafeta, authorization, contexto: str) -> bool:
    return _exigir(ESTAFETA, estafeta.gid, authorization, contexto, versao_da_senha(estafeta.password))


def exigir_cliente(user_id: str, authorization, contexto: str) -> bool:
    return _exigir(CLIENTE, user_id, authorization, contexto)


def cliente_autenticado(user_id: str, authorization) -> bool:
    """True só com um token válido DESTE cliente — sem transição. Para o que nunca pode ser feito
    só com o user_id (que era "U-" + 5 dígitos, fácil de adivinhar): usar cartões guardados."""
    corpo = ler(token_do_cabecalho(authorization))
    return bool(corpo) and corpo.get("t") == CLIENTE and str(corpo.get("s")) == str(user_id)


def quem(authorization) -> Optional[dict]:
    """Corpo do token válido do pedido (qualquer tipo), ou None."""
    return ler(token_do_cabecalho(authorization))
