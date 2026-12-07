# Arquivo: services/restaurantes_admin.py
"""Ecrã "Restaurantes" do painel do CTO: o que está mal configurado em cada restaurante e as ações
de gestão (mudar o estado, redefinir a senha, consultar a conta no Stripe).

As senhas nunca saem daqui: guardam-se com hash e não há forma de as ler. O que o painel mostra é
COMO estão guardadas — PBKDF2 atual (seguro), formatos antigos, ou texto simples (contas anteriores
à revisão de segurança de 12/11/2026 que ainda não entraram desde então).
"""
import secrets
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import stripe
from sqlalchemy.orm import Session

from core import senhas
from core.sql_models import (
    LISBON_TZ, DeliveryZoneDB, OrderDB, ProductDB, RestaurantDB, RestaurantHourDB, SubOrderDB,
)

ESTADOS = ("PENDING", "STRIPE_PENDING", "ACTIVE", "INACTIVE")
_ALFABETO_SENHA = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # sem 0/O, 1/l/I
OK, AVISO, CRITICO = "ok", "aviso", "critico"


class AcaoRecusada(Exception):
    """A ação pedida deixaria o restaurante num estado inválido; a mensagem diz porquê."""


# ── Senha ───────────────────────────────────────────────────────────────────

def formato_senha(guardada: Optional[str]) -> str:
    guardada = guardada or ""
    if not guardada:
        return "vazia"
    if guardada.startswith("pbkdf2_sha256$"):
        return "antigo" if senhas.precisa_rehash(guardada) else "seguro"
    if len(guardada) == 64 and all(c in "0123456789abcdef" for c in guardada):
        return "sem_salt"
    return "texto_simples"


_TEXTO_SENHA = {
    "seguro": (OK, "Senha guardada com hash seguro (PBKDF2)."),
    "antigo": (AVISO, "Hash PBKDF2 com menos iterações do que o atual; é atualizado no próximo login."),
    "sem_salt": (AVISO, "Hash SHA-256 sem salt (formato antigo); é convertido no próximo login."),
    "texto_simples": (CRITICO, "Senha guardada em TEXTO SIMPLES: quem ler a base vê-a. É convertida no próximo "
                               "login; se o restaurante não entra há muito, redefina-a."),
    "vazia": (CRITICO, "Sem senha: o restaurante não consegue entrar."),
}


# ── Validações ──────────────────────────────────────────────────────────────

def _aberto_agora(horas: List[RestaurantHourDB], agora: datetime) -> Optional[bool]:
    if not horas:
        return None
    local = agora.astimezone(LISBON_TZ)
    dia = (local.weekday() + 1) % 7  # RestaurantHourDB: 0 = domingo
    hhmm = local.strftime("%H:%M")
    for h in horas:
        if h.day_of_week != dia or h.is_closed:
            continue
        if h.open_time <= h.close_time:
            if h.open_time <= hhmm < h.close_time:
                return True
        elif hhmm >= h.open_time or hhmm < h.close_time:  # fecha depois da meia-noite
            return True
    return False


def _validacoes(r: RestaurantDB, horas: List[RestaurantHourDB], zonas: List[DeliveryZoneDB],
                produtos: List[ProductDB], pedidos: Dict) -> List[Dict]:
    v = []

    def add(chave, nivel, titulo, detalhe=""):
        v.append({"chave": chave, "nivel": nivel, "titulo": titulo, "detalhe": detalhe})

    nivel, texto = _TEXTO_SENHA[formato_senha(r.password)]
    add("senha", nivel, "Senha", texto)

    if not r.stripe_account_id:
        add("stripe", CRITICO, "Stripe", "Sem conta Stripe: não recebe pagamentos nem aparece na app.")
    elif not r.stripe_onboarding_completed:
        add("stripe", CRITICO, "Stripe", "Conta criada mas onboarding por concluir: os pedidos com este "
                                         "restaurante são recusados no checkout.")
    else:
        add("stripe", OK, "Stripe", "Onboarding concluído (segundo a base; use 'Consultar Stripe' para confirmar).")

    if r.status == "ACTIVE" and not r.stripe_onboarding_completed:
        add("estado", CRITICO, "Estado", "ACTIVE sem Stripe concluído: aparece na app mas o checkout recusa.")
    elif r.status == "ACTIVE":
        add("estado", OK, "Estado", "Ativo e visível na app.")
    elif r.status == "INACTIVE":
        add("estado", AVISO, "Estado", "Inativo: não aparece na app.")
    else:
        add("estado", AVISO, "Estado", f"{r.status or 'sem estado'}: ainda não aparece na app.")

    if r.latitude is None or r.longitude is None:
        add("localizacao", CRITICO, "Localização", "Sem coordenadas: não entra no cálculo de rotas nem de zonas.")
    else:
        add("localizacao", OK, "Localização", f"{r.latitude:.5f}, {r.longitude:.5f}")

    dias = {h.day_of_week for h in horas}
    if not horas:
        add("horario", CRITICO, "Horário", "Sem horário configurado.")
    elif len(dias) < 7:
        add("horario", AVISO, "Horário", f"Só {len(dias)} de 7 dias configurados.")
    else:
        add("horario", OK, "Horário", "7 dias configurados.")

    ativas = [z for z in zonas if z.enabled]
    if r.use_own_delivery:
        add("entrega", OK, "Entrega", "Estafeta próprio." + ("" if ativas else " Sem zonas de entrega ativas."))
    elif not ativas:
        add("entrega", AVISO, "Entrega", "Sem zonas de entrega ativas.")
    else:
        add("entrega", OK, "Entrega", f"{len(ativas)} zona(s) ativas, até {max(z.radius_km for z in ativas):g} km.")

    disponiveis = [p for p in produtos if p.is_available]
    sem_imagem = sum(1 for p in produtos if not p.image_url)
    sem_preco = sum(1 for p in produtos if not p.price or p.price <= 0)
    sem_transito = sum(1 for p in produtos if p.transit_tolerance_minutes is None)
    if not disponiveis:
        add("produtos", CRITICO, "Cardápio", f"{len(produtos)} produtos, nenhum disponível.")
    else:
        problemas = [t for n, t in ((sem_preco, "sem preço"), (sem_imagem, "sem imagem"),
                                    (sem_transito, "sem tolerância de trânsito")) if n]
        detalhe = f"{len(disponiveis)} de {len(produtos)} disponíveis"
        if problemas:
            contagens = {"sem preço": sem_preco, "sem imagem": sem_imagem, "sem tolerância de trânsito": sem_transito}
            detalhe += "; " + ", ".join(f"{contagens[t]} {t}" for t in problemas)
        add("produtos", CRITICO if sem_preco else (AVISO if problemas else OK), "Cardápio", detalhe + ".")

    if not r.phone:
        add("contacto", AVISO, "Contacto", "Sem telefone.")
    if not r.image_url:
        add("imagem", AVISO, "Imagem", "Sem imagem do restaurante.")
    if not r.gid:
        add("gid", CRITICO, "Identificador", "Sem gid: pedidos e app não o conseguem referenciar.")

    if pedidos["recebidos"] and pedidos["expirados"] / pedidos["recebidos"] >= 0.2:
        add("resposta", AVISO, "Resposta a pedidos",
            f"{pedidos['expirados']} de {pedidos['recebidos']} pedidos expiraram sem resposta nos últimos 30 dias.")
    return v


def _contagem(validacoes: List[Dict]) -> Dict[str, int]:
    return {n: sum(1 for x in validacoes if x["nivel"] == n) for n in (CRITICO, AVISO)}


def _dados(db: Session, restaurantes: List[RestaurantDB]):
    ids = [r.id for r in restaurantes]
    gids = [r.gid for r in restaurantes if r.gid]
    horas, zonas, produtos = defaultdict(list), defaultdict(list), defaultdict(list)
    if ids:
        for h in db.query(RestaurantHourDB).filter(RestaurantHourDB.restaurant_id.in_(ids)).all():
            horas[h.restaurant_id].append(h)
        for z in db.query(DeliveryZoneDB).filter(DeliveryZoneDB.restaurant_id.in_(ids)).all():
            zonas[z.restaurant_id].append(z)
        for p in db.query(ProductDB).filter(ProductDB.restaurant_id.in_(ids)).all():
            produtos[p.restaurant_id].append(p)
    pedidos = defaultdict(lambda: {"recebidos": 0, "expirados": 0, "ultimo": None})
    if gids:
        desde = datetime.now(timezone.utc) - timedelta(days=30)
        subs = (db.query(SubOrderDB.restaurant_gid, SubOrderDB.declined_at, SubOrderDB.decline_reason, OrderDB.created_at)
                .join(OrderDB, OrderDB.gid == SubOrderDB.master_order_gid)
                .filter(SubOrderDB.restaurant_gid.in_(gids), OrderDB.created_at >= desde).all())
        for gid, recusado, motivo, criado in subs:
            linha = pedidos[gid]
            linha["recebidos"] += 1
            if recusado and (motivo or "").startswith("Sem resposta do restaurante"):
                linha["expirados"] += 1
            criado = criado.replace(tzinfo=timezone.utc) if criado and criado.tzinfo is None else criado
            if criado and (linha["ultimo"] is None or criado > linha["ultimo"]):
                linha["ultimo"] = criado
    return horas, zonas, produtos, pedidos


def _linha(r: RestaurantDB, horas, zonas, produtos, pedidos, agora: datetime) -> Dict:
    p = pedidos[r.gid] if r.gid else {"recebidos": 0, "expirados": 0, "ultimo": None}
    validacoes = _validacoes(r, horas[r.id], zonas[r.id], produtos[r.id], p)
    return {
        "gid": r.gid, "id": r.id, "nome": r.name, "login": r.login, "categoria": r.category,
        "estado": r.status, "plano": r.plan, "licenca": r.license,
        "telefone": r.phone, "morada": r.address,
        "stripe_conta": r.stripe_account_id, "stripe_concluido": bool(r.stripe_onboarding_completed),
        "estafeta_proprio": bool(r.use_own_delivery),
        "senha": formato_senha(r.password),
        "aberto_agora": _aberto_agora(horas[r.id], agora),
        "produtos": len(produtos[r.id]),
        "pedidos_30d": p["recebidos"], "expirados_30d": p["expirados"],
        "ultimo_pedido": p["ultimo"].isoformat() if p["ultimo"] else None,
        "validacoes": validacoes,
        "problemas": _contagem(validacoes),
    }


def listar(db: Session, agora: Optional[datetime] = None) -> List[Dict]:
    agora = agora or datetime.now(timezone.utc)
    restaurantes = db.query(RestaurantDB).order_by(RestaurantDB.name).all()
    horas, zonas, produtos, pedidos = _dados(db, restaurantes)
    linhas = [_linha(r, horas, zonas, produtos, pedidos, agora) for r in restaurantes]
    return sorted(linhas, key=lambda l: (-l["problemas"][CRITICO], -l["problemas"][AVISO], (l["nome"] or "").lower()))


def obter(db: Session, gid: str) -> Optional[RestaurantDB]:
    return db.query(RestaurantDB).filter(RestaurantDB.gid == gid).first()


def detalhe(db: Session, r: RestaurantDB, agora: Optional[datetime] = None) -> Dict:
    agora = agora or datetime.now(timezone.utc)
    horas, zonas, produtos, pedidos = _dados(db, [r])
    linha = _linha(r, horas, zonas, produtos, pedidos, agora)
    nomes_dia = ["Domingo", "Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado"]
    linha["horario"] = [{"dia": nomes_dia[h.day_of_week], "abre": h.open_time, "fecha": h.close_time,
                         "fechado": bool(h.is_closed)} for h in sorted(horas[r.id], key=lambda h: h.day_of_week)]
    linha["zonas"] = [{"zona": z.zone, "raio_km": z.radius_km, "preco": z.price, "ativa": bool(z.enabled)}
                      for z in sorted(zonas[r.id], key=lambda z: z.zone)]
    return linha


# ── Stripe ──────────────────────────────────────────────────────────────────

def consultar_stripe(r: RestaurantDB) -> Dict:
    """Estado real da conta no Stripe agora (só leitura: não muda nada na base)."""
    if not r.stripe_account_id:
        return {"conta": None, "erro": "Restaurante sem conta Stripe."}
    try:
        conta = stripe.Account.retrieve(r.stripe_account_id)
    except stripe.error.StripeError as e:
        return {"conta": r.stripe_account_id, "erro": f"Stripe recusou a consulta: {getattr(e, 'user_message', None) or e}"}
    req = conta.get("requirements") or {}
    concluido = bool(conta.get("details_submitted") and conta.get("charges_enabled") and conta.get("payouts_enabled"))
    return {
        "conta": r.stripe_account_id,
        "dados_enviados": bool(conta.get("details_submitted")),
        "cobrancas_ativas": bool(conta.get("charges_enabled")),
        "pagamentos_ativos": bool(conta.get("payouts_enabled")),
        "pendentes_agora": list(req.get("currently_due") or []),
        "pendentes_atrasados": list(req.get("past_due") or []),
        "motivo_bloqueio": req.get("disabled_reason"),
        "prazo": req.get("current_deadline"),
        "concluido_no_stripe": concluido,
        "concluido_na_base": bool(r.stripe_onboarding_completed),
        "diverge": concluido != bool(r.stripe_onboarding_completed),
    }


# ── Ações ───────────────────────────────────────────────────────────────────

def mudar_estado(db: Session, r: RestaurantDB, novo: str) -> str:
    novo = (novo or "").strip().upper()
    if novo not in ESTADOS:
        raise AcaoRecusada(f"Estado inválido: use um de {', '.join(ESTADOS)}.")
    if novo == "ACTIVE" and not (r.stripe_account_id and r.stripe_onboarding_completed):
        raise AcaoRecusada("Não é possível ativar sem o onboarding do Stripe concluído: o restaurante apareceria "
                           "na app e todos os pedidos seriam recusados no checkout.")
    antigo = r.status
    r.status = novo
    db.commit()
    return antigo


def redefinir_senha(db: Session, r: RestaurantDB) -> str:
    """Nova senha temporária (devolvida UMA vez). Termina as sessões abertas do restaurante: a versão
    do token deriva da senha guardada (core/acesso.py)."""
    nova = "".join(secrets.choice(_ALFABETO_SENHA) for _ in range(12))
    r.password = senhas.gerar_hash(nova)
    db.commit()
    return nova
