# Arquivo: services/painel_admin.py
"""Números do painel do CTO (/admin): dinheiro, funil de pedidos e saúde da IA.

Só leitura. Cada bloco responde a uma pergunta que hoje só se respondia a ler logs:

- dinheiro: há autorizações presas, pagamentos que o worker já desistiu de reconciliar, repasses
  a restaurantes ou estafetas por fazer, estornos?
- funil: quantos pedidos chegam a cada etapa, quanto tempo demoram, que restaurantes deixam
  sub-pedidos expirar sem resposta?
- ia: a IA está rápida, cumpre o que promete ("adicionei ao carrinho") e não inventa preços?

As consultas trazem as linhas do período e agregam em Python: os volumes do Koma (centenas de
pedidos e uns milhares de turnos por semana) não justificam SQL específico de MySQL, e assim o
mesmo código corre nos testes em SQLite.
"""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional

from sqlalchemy.orm import Session

from core.status_pedido import _EM_ENTREGA
from core.sql_models import (
    AdminAuditoriaDB, DeliveryRouteDB, DriverDB, IaUsoDB, OrderDB, RestaurantDB, SubOrderDB, TelemetriaTurnoDB,
)
from services import custo_ia

# Mesmo prazo de services/payment_reconciliation_service.py (MAX_ORDER_AGE_MINUTES): depois dele o
# worker deixa de olhar para um pedido em PENDING_PAYMENT — fica preso sem ninguém ver.
MINUTOS_RECONCILIACAO = 60
_LIMITE_LISTA = 50


def _utc(dt: Optional[datetime]) -> Optional[datetime]:
    """O MySQL devolve datas sem fuso (gravadas em UTC); normaliza para comparar e subtrair."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    dt = _utc(dt)
    return dt.isoformat() if dt else None


def _percentil(valores: List[float], p: float) -> Optional[float]:
    valores = sorted(v for v in valores if v is not None)
    if not valores:
        return None
    k = (len(valores) - 1) * p
    baixo, alto = int(k), min(int(k) + 1, len(valores) - 1)
    return round(valores[baixo] + (valores[alto] - valores[baixo]) * (k - baixo), 1)


def _taxa(parte: int, total: int) -> Optional[float]:
    return round(parte / total, 4) if total else None


def _dias(desde: datetime, agora: datetime) -> List[str]:
    dia, fim, saida = desde.date(), agora.date(), []
    while dia <= fim:
        saida.append(dia.isoformat())
        dia += timedelta(days=1)
    return saida


def _serie_por_dia(datas: Iterable[Optional[datetime]], desde: datetime, agora: datetime) -> List[Dict]:
    contagem = Counter(_utc(d).date().isoformat() for d in datas if d is not None)
    return [{"dia": d, "valor": contagem.get(d, 0)} for d in _dias(desde, agora)]


def _pedido_curto(o: OrderDB) -> Dict:
    return {
        "id": o.id, "gid": o.gid, "total": o.total, "status": o.status,
        "payment_status": o.payment_status, "payment_flow": o.payment_flow,
        "criado_em": _iso(o.created_at),
    }


# ── Dinheiro ─────────────────────────────────────────────────────────────────

def dinheiro(db: Session, desde: datetime, agora: datetime, restaurante_gid: Optional[str] = None) -> Dict:
    """Com `restaurante_gid`, só pedidos que têm um sub-pedido desse restaurante, e os valores passam a
    ser os dos sub-pedidos dele (num pedido com 2 restaurantes, a parte do outro não conta). A taxa de
    serviço é do pedido inteiro e não se divide por restaurante: fica None."""
    dele: Dict[str, List[SubOrderDB]] = defaultdict(list)
    if restaurante_gid:
        for s in db.query(SubOrderDB).filter(SubOrderDB.restaurant_gid == restaurante_gid).all():
            dele[s.master_order_gid].append(s)

    def incluir(o: OrderDB) -> bool:
        return not restaurante_gid or o.gid in dele

    def valor(o: OrderDB, do_pedido: Optional[float]) -> float:
        if restaurante_gid:
            return sum(s.total or 0.0 for s in dele.get(o.gid, []))
        return do_pedido or 0.0

    pedidos = [o for o in db.query(OrderDB).filter(OrderDB.created_at >= desde).all() if incluir(o)]
    pagos = [o for o in pedidos if o.payment_status == "CAPTURED"
             or (o.payment_flow != "MANUAL_CAPTURE" and o.status not in ("PENDING_PAYMENT", "Cancelado", None)
                 and o.payment_status in (None, "CAPTURED"))]
    volume = sum(valor(o, o.captured_amount if o.captured_amount is not None else o.total) for o in pagos)

    # 1) Autorizações (MANUAL_CAPTURE) ainda por resolver; "presas" = prazo de segurança já passou.
    autorizados = [o for o in db.query(OrderDB).filter(
        OrderDB.payment_flow == "MANUAL_CAPTURE", OrderDB.payment_status == "AUTHORIZED").all() if incluir(o)]
    presas = [o for o in autorizados if o.authorization_expires_at and _utc(o.authorization_expires_at) <= agora]

    # 2) Pedidos à espera de pagamento há mais tempo do que o worker de reconciliação olha.
    limite_reconc = agora - timedelta(minutes=MINUTOS_RECONCILIACAO)
    esquecidos = [o for o in db.query(OrderDB).filter(
        OrderDB.status == "PENDING_PAYMENT", OrderDB.payment_intent_id.isnot(None),
        OrderDB.created_at < limite_reconc, OrderDB.created_at >= agora - timedelta(days=30),
    ).order_by(OrderDB.created_at.desc()).all() if incluir(o)]

    # 3) Repasses a restaurantes: capturado, sub-pedido aceite, sem transfer. O worker só tenta 24 h.
    capturados = [o for o in db.query(OrderDB).filter(
        OrderDB.payment_flow == "MANUAL_CAPTURE", OrderDB.payment_status == "CAPTURED",
        OrderDB.created_at >= agora - timedelta(days=30),
    ).all() if incluir(o)]
    repasses_rest = []
    for o in capturados:
        for s in o.sub_orders:
            if restaurante_gid and s.restaurant_gid != restaurante_gid:
                continue
            if s.accepted_at is not None and not s.stripe_transfer_id:
                repasses_rest.append({
                    "pedido_id": o.id, "sub_gid": s.gid, "restaurante": s.restaurant_name,
                    "valor": s.total, "aceite_em": _iso(s.accepted_at),
                    "fora_da_janela_do_worker": _utc(o.created_at) < agora - timedelta(hours=24),
                })

    # 4) Repasses a estafetas: rota concluída com sub-pedidos entregues sem transfer.
    rotas = db.query(DeliveryRouteDB).filter(
        DeliveryRouteDB.status == "COMPLETED", DeliveryRouteDB.completed_at >= agora - timedelta(days=30)).all()
    if restaurante_gid:
        rotas = [r for r in rotas if any(st.sub_order is not None and st.sub_order.restaurant_gid == restaurante_gid
                                         for st in r.stops)]
    estafetas = {d.gid: d for d in db.query(DriverDB).filter(
        DriverDB.gid.in_({r.driver_gid for r in rotas if r.driver_gid})).all()} if rotas else {}
    repasses_est = []
    for r in rotas:
        entregues = [st.sub_order for st in r.stops
                     if st.sub_order is not None and (st.sub_order.status or "").lower() == "entregue"]
        if not entregues or all(s.driver_payment_transfer_id for s in entregues):
            continue
        d = estafetas.get(r.driver_gid)
        if d is None:
            motivo = "estafeta não encontrado"
        elif not d.stripe_account_id or not d.stripe_onboarding_completed:
            motivo = "estafeta sem conta Stripe apta"
        else:
            motivo = "pagamento do cliente por capturar ou falha no Stripe"
        repasses_est.append({
            "rota_gid": r.gid, "estafeta": d.name if d else None, "valor": r.estimated_fee,
            "concluida_em": _iso(r.completed_at), "motivo_provavel": motivo,
            "fora_da_janela_do_worker": _utc(r.completed_at) < agora - timedelta(days=7),
        })

    # 5) Estornos e repasses revertidos no período.
    estornados = [o for o in pedidos if o.payment_status == "REFUNDED"]
    q_revertidos = db.query(SubOrderDB).join(OrderDB, OrderDB.gid == SubOrderDB.master_order_gid).filter(
        OrderDB.created_at >= desde, SubOrderDB.stripe_transfer_reversed > 0)
    if restaurante_gid:
        q_revertidos = q_revertidos.filter(SubOrderDB.restaurant_gid == restaurante_gid)
    revertidos = q_revertidos.all()

    if restaurante_gid:
        taxas_entrega = sum(s.delivery_fee or 0.0 for o in pagos for s in dele.get(o.gid, []))
    else:
        taxas_entrega = sum(o.total_delivery_fee or 0.0 for o in pagos)

    def resumo_pedido(o: OrderDB) -> Dict:
        linha = _pedido_curto(o)
        if restaurante_gid:
            linha["total"] = round(valor(o, None), 2)
        return linha

    return {
        "volume_pago": round(volume, 2),
        "pedidos_pagos": len(pagos),
        "ticket_medio": round(volume / len(pagos), 2) if pagos else None,
        "taxas_servico": None if restaurante_gid else round(sum(o.total_service_fee or 0.0 for o in pagos), 2),
        "taxas_entrega": round(taxas_entrega, 2),
        "autorizacoes_abertas": {"quantidade": len(autorizados),
                                 "valor": round(sum(valor(o, o.authorized_amount or o.total) for o in autorizados), 2)},
        "autorizacoes_presas": [resumo_pedido(o) for o in presas[:_LIMITE_LISTA]],
        "pagamentos_esquecidos": [resumo_pedido(o) for o in esquecidos[:_LIMITE_LISTA]],
        "repasses_restaurantes_pendentes": repasses_rest[:_LIMITE_LISTA],
        "repasses_estafetas_pendentes": repasses_est[:_LIMITE_LISTA],
        "estornos": {"quantidade": len(estornados),
                     "valor": round(sum(valor(o, o.captured_amount or o.total) for o in estornados), 2)},
        "repasses_revertidos": {"quantidade": len(revertidos),
                                "valor": round(sum(s.stripe_transfer_reversed or 0.0 for s in revertidos), 2)},
    }


# ── Funil de pedidos ─────────────────────────────────────────────────────────

def _expirou(s: SubOrderDB) -> bool:
    return bool(s.declined_at) and (s.decline_reason or "").startswith("Sem resposta do restaurante")


def _saiu(estado: Optional[str]) -> bool:
    estado = (estado or "").strip()
    return estado == "Entregue" or estado.lower() in _EM_ENTREGA


def _por_restaurante(subs: List[SubOrderDB], criado: Dict[str, datetime]) -> List[Dict]:
    """Uma linha por restaurante com o que lhe aconteceu no período: é o que permite comparar
    restaurantes e escolher um para ver o funil só dele."""
    grupos: Dict[str, List[SubOrderDB]] = defaultdict(list)
    for s in subs:
        grupos[s.restaurant_gid or ""].append(s)
    linhas = []
    for gid, lista in grupos.items():
        aceites = [s for s in lista if s.accepted_at]
        tempos = [(_utc(s.accepted_at) - criado[s.master_order_gid]).total_seconds() / 60
                  for s in aceites if criado.get(s.master_order_gid)]
        expirados = sum(1 for s in lista if _expirou(s))
        linhas.append({
            "gid": gid or None,
            "restaurante": next((s.restaurant_name for s in lista if s.restaurant_name), None) or gid or "?",
            "recebidos": len(lista),
            "aceites": len(aceites),
            "entregues": sum(1 for s in lista if (s.status or "").strip() == "Entregue"),
            "expirados": expirados,
            "recusados": sum(1 for s in lista if s.declined_at and not _expirou(s)),
            "taxa_expiracao": _taxa(expirados, len(lista)),
            "vendas": round(sum(s.total or 0.0 for s in aceites), 2),
            "minutos_aceite_p50": _percentil(tempos, 0.5),
        })
    return sorted(linhas, key=lambda x: (-x["recebidos"], x["restaurante"]))


def funil(db: Session, desde: datetime, agora: datetime, restaurante_gid: Optional[str] = None) -> Dict:
    """Funil do período. Com `restaurante_gid`, só os sub-pedidos desse restaurante: cada etapa conta
    o que ELE fez (recebeu, aceitou, despachou, entregou), não o estado do pedido inteiro, que num
    pedido com 2 restaurantes também depende do outro."""
    pedidos = db.query(OrderDB).filter(OrderDB.created_at >= desde).all()
    gids = [o.gid for o in pedidos if o.gid]
    subs = db.query(SubOrderDB).filter(SubOrderDB.master_order_gid.in_(gids)).all() if gids else []
    criado = {o.gid: _utc(o.created_at) for o in pedidos}
    tabela = _por_restaurante(subs, criado)  # sempre de todos: é a lista para escolher

    restaurante = None
    if restaurante_gid:
        subs = [s for s in subs if s.restaurant_gid == restaurante_gid]
        com_restaurante = {s.master_order_gid for s in subs}
        pedidos = [o for o in pedidos if o.gid in com_restaurante]
        gids = [o.gid for o in pedidos]
        r = db.query(RestaurantDB).filter(RestaurantDB.gid == restaurante_gid).first()
        restaurante = {"gid": restaurante_gid,
                       "nome": (r.name if r else None) or next((s.restaurant_name for s in subs), None) or restaurante_gid}

    rotas = db.query(DeliveryRouteDB).filter(DeliveryRouteDB.master_order_gid.in_(gids)).all() if gids else []
    pago = {o.gid: o.status != "PENDING_PAYMENT" and o.payment_status not in ("FAILED", "REQUIRES_PAYMENT")
            for o in pedidos}

    if restaurante_gid:
        etapas = [
            {"etapa": "Recebidos", "valor": len(subs)},
            {"etapa": "Pagos ou autorizados", "valor": sum(1 for s in subs if pago.get(s.master_order_gid))},
            {"etapa": "Aceites pelo restaurante", "valor": sum(1 for s in subs if s.accepted_at)},
            {"etapa": "Saíram para entrega", "valor": sum(1 for s in subs if _saiu(s.status))},
            {"etapa": "Entregues", "valor": sum(1 for s in subs if (s.status or "").strip() == "Entregue")},
        ]
        cancelados = sum(1 for s in subs if s.status == "Cancelado")
        por_estado = Counter(s.status or "?" for s in subs)
        datas = [criado.get(s.master_order_gid) for s in subs]
    else:
        etapas = [
            {"etapa": "Criados", "valor": len(pedidos)},
            {"etapa": "Pagos ou autorizados", "valor": sum(1 for o in pedidos if pago[o.gid])},
            {"etapa": "Aceites por um restaurante", "valor": len({s.master_order_gid for s in subs if s.accepted_at})},
            {"etapa": "Saíram para entrega", "valor": sum(1 for o in pedidos if o.status in ("Saiu para Entrega", "Entregue"))},
            {"etapa": "Entregues", "valor": sum(1 for o in pedidos if o.status == "Entregue")},
        ]
        cancelados = sum(1 for o in pedidos if o.status == "Cancelado")
        por_estado = Counter(o.status or "?" for o in pedidos)
        datas = [o.created_at for o in pedidos]

    tempos_aceite = [(_utc(s.accepted_at) - criado[s.master_order_gid]).total_seconds() / 60
                     for s in subs if s.accepted_at and criado.get(s.master_order_gid)]
    tempos_entrega = [(_utc(r.completed_at) - criado[r.master_order_gid]).total_seconds() / 60
                      for r in rotas if r.completed_at and criado.get(r.master_order_gid)]
    estados_rotas = Counter(r.status for r in rotas)
    return {
        "restaurante": restaurante,
        "etapas": etapas,
        "cancelados": cancelados,
        "vendas": round(sum(s.total or 0.0 for s in subs if s.accepted_at), 2),
        "por_dia": _serie_por_dia(datas, desde, agora),
        "por_estado": dict(por_estado),
        "minutos_ate_aceite": {"p50": _percentil(tempos_aceite, 0.5), "p90": _percentil(tempos_aceite, 0.9)},
        "minutos_ate_entrega": {"p50": _percentil(tempos_entrega, 0.5), "p90": _percentil(tempos_entrega, 0.9)},
        "sub_pedidos": {"total": len(subs), "expirados_sem_resposta": sum(1 for s in subs if _expirou(s)),
                        "recusados": sum(1 for s in subs if s.declined_at and not _expirou(s))},
        "por_restaurante": tabela,
        "rotas": {"total": len(rotas), "por_estado": dict(estados_rotas),
                  "taxa_expiradas": _taxa(estados_rotas.get("EXPIRED", 0), len(rotas))},
    }


def periodo(dias: int, agora: Optional[datetime] = None):
    agora = _utc(agora) or datetime.now(timezone.utc)
    desde = (agora - timedelta(days=dias - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return desde, agora


# ── IA ───────────────────────────────────────────────────────────────────────

def ia(db: Session, desde: datetime, agora: datetime, restaurante_gid: Optional[str] = None) -> Dict:
    """Com `restaurante_gid`, só os turnos de conversas dentro desse restaurante. As conversas gerais
    (sem restaurante, ex.: "o que há para jantar?") ficam de fora do filtro."""
    q = db.query(TelemetriaTurnoDB).filter(TelemetriaTurnoDB.criado_em >= desde)
    if restaurante_gid:
        q = q.filter(TelemetriaTurnoDB.restaurant_gid == restaurante_gid)
    turnos = q.all()
    n = len(turnos)
    com_promessa = [t for t in turnos if t.promessa_de_acao]
    fallbacks = Counter(t.motivo_fallback for t in turnos if t.motivo_fallback)

    nomes = {r.gid: r.name for r in db.query(RestaurantDB.gid, RestaurantDB.name).all()} if n else {}
    por_restaurante = defaultdict(lambda: {"turnos": 0, "sem_execucao": 0, "preco": 0})
    for t in turnos:
        linha = por_restaurante[t.restaurant_gid or "(geral)"]
        linha["turnos"] += 1
        linha["sem_execucao"] += int(bool(t.promessa_sem_execucao))
        linha["preco"] += int(bool(t.divergencia_de_preco))
    problemas = sorted(
        ({"restaurante": nomes.get(gid, gid), **v} for gid, v in por_restaurante.items()
         if v["sem_execucao"] or v["preco"]),
        key=lambda x: -(x["sem_execucao"] + x["preco"]))[:10]

    return {
        "turnos": n,
        "por_dia": _serie_por_dia((t.criado_em for t in turnos), desde, agora),
        "ms_total": {"p50": _percentil([t.ms_total for t in turnos], 0.5),
                     "p95": _percentil([t.ms_total for t in turnos], 0.95)},
        "ms_primeiro_token": {"p50": _percentil([t.ms_ttft for t in turnos], 0.5),
                              "p95": _percentil([t.ms_ttft for t in turnos], 0.95)},
        "ms_pesquisa": {"p50": _percentil([t.ms_e5 for t in turnos], 0.5),
                        "p95": _percentil([t.ms_e5 for t in turnos], 0.95)},
        # "a IA disse que adicionou e não adicionou" — sobre os turnos em que prometeu uma ação
        "promessa_sem_execucao": {"quantidade": sum(1 for t in turnos if t.promessa_sem_execucao),
                                  "taxa": _taxa(sum(1 for t in com_promessa if t.promessa_sem_execucao), len(com_promessa))},
        "divergencia_de_preco": {"quantidade": sum(1 for t in turnos if t.divergencia_de_preco),
                                 "taxa": _taxa(sum(1 for t in turnos if t.divergencia_de_preco), n)},
        "fallback": {"quantidade": sum(fallbacks.values()), "taxa": _taxa(sum(fallbacks.values()), n),
                     "motivos": dict(fallbacks.most_common(8))},
        "limite_restaurantes_atingido": sum(1 for t in turnos if t.limite_restaurantes_atingido),
        "por_modelo": dict(Counter(t.modelo or "?" for t in turnos)),
        "tokens_prompt_medio": round(sum(t.tokens_prompt_estimado or 0 for t in turnos) / n) if n else None,
        "restaurantes_com_problemas": problemas,
        "custo": custo(db, desde, agora),
    }


def custo(db: Session, desde: datetime, agora: datetime) -> Dict:
    """Custo do Gemini no período e desde que começou a ser medido. Não segue o filtro de restaurante:
    a pesquisa e as conversas gerais não pertencem a nenhum."""
    todas = db.query(IaUsoDB).filter(IaUsoDB.criado_em <= agora).all()
    if not todas:
        return {"medido_desde": None, "periodo": custo_ia.resumir([]), "total": custo_ia.resumir([])}
    periodo_ = [l for l in todas if _utc(l.criado_em) >= desde]
    p = custo_ia.resumir(periodo_)
    p["por_dia"] = [{"dia": d, "valor": p["por_dia"].get(d, 0.0)} for d in _dias(desde, agora)]
    return {
        "medido_desde": _iso(min(l.criado_em for l in todas)),
        "periodo": p,
        "total": custo_ia.resumir(todas),
    }


# ── Painel completo ──────────────────────────────────────────────────────────

def resumo(db: Session, dias: int = 7, agora: Optional[datetime] = None,
           restaurante_gid: Optional[str] = None) -> Dict:
    """Painel inteiro do período; com `restaurante_gid`, as três secções só desse restaurante."""
    desde, agora = periodo(dias, agora)
    f = funil(db, desde, agora, restaurante_gid=restaurante_gid)
    return {
        "gerado_em": agora.isoformat(),
        "desde": desde.isoformat(),
        "dias": dias,
        "restaurante": f["restaurante"],
        "dinheiro": dinheiro(db, desde, agora, restaurante_gid=restaurante_gid),
        "funil": f,
        "ia": ia(db, desde, agora, restaurante_gid=restaurante_gid),
    }


def auditoria_recente(db: Session, limite: int = 100) -> List[Dict]:
    linhas = db.query(AdminAuditoriaDB).order_by(AdminAuditoriaDB.id.desc()).limit(limite).all()
    return [{"quando": _iso(a.criado_em), "admin": a.admin_login, "acao": a.acao,
             "alvo": a.alvo, "ip": a.ip} for a in linhas]
