# Arquivo: api/routes/admin_routes.py
"""API do painel do CTO (/admin). A página está em static_admin/ e é servida por main.py.

Entrada: login + senha + código TOTP -> token `admin` de 12 h (core/acesso.py), enviado em
`Authorization: Bearer`. Não há transição: sem token válido, 401 sempre. As contas são criadas só
por scripts/criar_admin.py. Cada login (certo ou errado) fica em admin_auditoria.

Contra adivinhar senhas: o nginx limita /admin/api/login por IP (zona login) e, aqui, 5 falhas
seguidas bloqueiam a conta 15 minutos.
"""
import json
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from core import acesso, senhas, totp
from core.database import get_db
from core.sql_models import AdminAuditoriaDB, AdminDB
from services import painel_admin, restaurantes_admin

router = APIRouter(prefix="/admin/api", tags=["admin"])

MAX_FALHAS = 5
MINUTOS_BLOQUEIO = 15
# Corre o PBKDF2 mesmo quando o login não existe: a resposta demora o mesmo e não revela que contas há.
_HASH_FICTICIO = senhas.gerar_hash("conta-que-nao-existe")


class NovoEstado(BaseModel):
    estado: str


class LoginAdmin(BaseModel):
    login: str
    senha: str
    codigo: str


def _ip(request: Request) -> Optional[str]:
    # Atrás do nginx (127.0.0.1) o IP real vem em X-Real-IP; de outra origem não se confia no cabeçalho.
    cliente = request.client.host if request.client else None
    if cliente in ("127.0.0.1", "::1"):
        return request.headers.get("x-real-ip") or cliente
    return cliente


def registar(db: Session, acao: str, admin_login: Optional[str], ip: Optional[str],
             alvo: Optional[str] = None, detalhe: Optional[dict] = None) -> None:
    db.add(AdminAuditoriaDB(acao=acao, admin_login=admin_login, ip=ip, alvo=alvo,
                            detalhe=json.dumps(detalhe, ensure_ascii=False) if detalhe else None))
    db.commit()


def _agora() -> datetime:
    return datetime.now(timezone.utc)


def exigir_admin(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)) -> AdminDB:
    corpo = acesso.quem(authorization)
    if not corpo or corpo.get("t") != acesso.ADMIN:
        raise HTTPException(status_code=401, detail="Sessão de administração em falta ou expirada.")
    admin = db.query(AdminDB).filter(AdminDB.login == corpo.get("s")).first()
    if admin is None or not admin.ativo or corpo.get("v") != acesso.versao_da_senha(admin.password + admin.totp_secret):
        raise HTTPException(status_code=401, detail="Sessão de administração inválida. Entre de novo.")
    return admin


@router.post("/login")
def login(dados: LoginAdmin, request: Request, db: Session = Depends(get_db)):
    ip = _ip(request)
    login_limpo = (dados.login or "").strip()[:100]
    admin = db.query(AdminDB).filter(AdminDB.login == login_limpo).first()
    recusa = HTTPException(status_code=401, detail="Login, senha ou código errados.")

    if admin is None:
        senhas.verificar(dados.senha, _HASH_FICTICIO)
        registar(db, "login_falhou", login_limpo, ip, detalhe={"motivo": "conta inexistente"})
        raise recusa

    bloqueio = painel_admin._utc(admin.bloqueado_ate)
    if bloqueio and bloqueio > _agora():
        registar(db, "login_bloqueado", admin.login, ip)
        raise HTTPException(status_code=429, detail="Conta bloqueada temporariamente. Tente mais tarde.")

    senha_ok = senhas.verificar(dados.senha, admin.password)
    passo = totp.verificar(admin.totp_secret, dados.codigo, admin.totp_ultimo_passo or 0) if senha_ok else None
    if not admin.ativo or not senha_ok or passo is None:
        admin.falhas_seguidas = (admin.falhas_seguidas or 0) + 1
        motivo = "inativa" if not admin.ativo else ("senha" if not senha_ok else "codigo")
        if admin.falhas_seguidas >= MAX_FALHAS:
            admin.bloqueado_ate = _agora() + timedelta(minutes=MINUTOS_BLOQUEIO)
            admin.falhas_seguidas = 0
            motivo += " (conta bloqueada)"
        db.commit()
        registar(db, "login_falhou", admin.login, ip, detalhe={"motivo": motivo})
        raise recusa

    admin.falhas_seguidas = 0
    admin.bloqueado_ate = None
    admin.totp_ultimo_passo = passo
    if senhas.precisa_rehash(admin.password):
        admin.password = senhas.gerar_hash(dados.senha)
    db.commit()
    token = acesso.emitir(acesso.ADMIN, admin.login, acesso.versao_da_senha(admin.password + admin.totp_secret))
    if not token:
        raise HTTPException(status_code=503, detail="AUTH_SECRET em falta no servidor.")
    registar(db, "login_ok", admin.login, ip)
    return {"token": token, "login": admin.login}


@router.get("/eu")
def eu(admin: AdminDB = Depends(exigir_admin)):
    return {"login": admin.login}


@router.get("/resumo")
def resumo(dias: int = Query(7, ge=1, le=90), restaurante: Optional[str] = Query(None, max_length=255),
           admin: AdminDB = Depends(exigir_admin), db: Session = Depends(get_db)):
    """Painel do período; `restaurante` (gid) filtra dinheiro, pedidos e IA por esse restaurante."""
    return painel_admin.resumo(db, dias=dias, restaurante_gid=(restaurante or "").strip() or None)


@router.get("/auditoria")
def auditoria(admin: AdminDB = Depends(exigir_admin), db: Session = Depends(get_db)):
    return {"eventos": painel_admin.auditoria_recente(db)}


# ── Restaurantes ─────────────────────────────────────────────────────────────

def _restaurante(db: Session, gid: str):
    r = restaurantes_admin.obter(db, gid)
    if r is None:
        raise HTTPException(status_code=404, detail="Restaurante não encontrado.")
    return r


@router.get("/restaurantes")
def restaurantes(admin: AdminDB = Depends(exigir_admin), db: Session = Depends(get_db)):
    return {"restaurantes": restaurantes_admin.listar(db)}


@router.get("/restaurantes/{gid}")
def restaurante(gid: str, admin: AdminDB = Depends(exigir_admin), db: Session = Depends(get_db)):
    return restaurantes_admin.detalhe(db, _restaurante(db, gid))


@router.get("/restaurantes/{gid}/stripe")
def restaurante_stripe(gid: str, request: Request, admin: AdminDB = Depends(exigir_admin),
                       db: Session = Depends(get_db)):
    r = _restaurante(db, gid)
    resultado = restaurantes_admin.consultar_stripe(r)
    registar(db, "restaurante_stripe_consultado", admin.login, _ip(request), alvo=gid,
             detalhe={"diverge": resultado.get("diverge"), "erro": resultado.get("erro")})
    return resultado


@router.post("/restaurantes/{gid}/estado")
def restaurante_estado(gid: str, dados: NovoEstado, request: Request, admin: AdminDB = Depends(exigir_admin),
                       db: Session = Depends(get_db)):
    r = _restaurante(db, gid)
    try:
        antigo = restaurantes_admin.mudar_estado(db, r, dados.estado)
    except restaurantes_admin.AcaoRecusada as e:
        raise HTTPException(status_code=409, detail=str(e))
    registar(db, "restaurante_estado", admin.login, _ip(request), alvo=gid,
             detalhe={"de": antigo, "para": r.status})
    return restaurantes_admin.detalhe(db, r)


@router.post("/restaurantes/{gid}/redefinir-senha")
def restaurante_redefinir_senha(gid: str, request: Request, admin: AdminDB = Depends(exigir_admin),
                                db: Session = Depends(get_db)):
    r = _restaurante(db, gid)
    nova = restaurantes_admin.redefinir_senha(db, r)
    registar(db, "restaurante_senha_redefinida", admin.login, _ip(request), alvo=gid)  # nunca a senha
    return {"senha_temporaria": nova, "login": r.login}
