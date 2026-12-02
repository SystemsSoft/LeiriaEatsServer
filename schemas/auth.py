# Arquivo: schemas/auth.py
from typing import Optional

from pydantic import BaseModel

class LoginRequest(BaseModel):
    login: str
    password: str

class LoginResponse(BaseModel):
    authenticated: bool
    restaurant_id: int
    gid: str
    name: str
    message: str
    # True quando o restaurante ainda não concluiu o cadastro na Stripe: entra no painel em modo
    # limitado (a gestão mostra o aviso "Ative os pagamentos") e não aparece aos clientes.
    stripe_pending: bool = False
    # Token de acesso (core/acesso.py): a gestão envia-o em "Authorization: Bearer ..." em todas as
    # rotas do restaurante. Validade de 30 dias; mudar a senha invalida-o.
    token: Optional[str] = None