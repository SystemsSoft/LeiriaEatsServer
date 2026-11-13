# Arquivo: core/status_pedido.py
"""O estado do pedido principal acompanha os sub-pedidos.

A app de pedidos mostra, na lista, o estado do PEDIDO PRINCIPAL (`orders.status`) e, dentro de cada
pedido, o de cada sub-pedido. O restaurante e o estafeta só mexem nos sub-pedidos (aceitar, "Em
Preparo", "A caminho", "Entregue"…), por isso o principal ficava em "Pendente" para sempre: o cliente
via o pedido parado mesmo depois de o restaurante o aceitar (13/11/2026, pedido #114: sub-pedido
"Entregue", principal "Pendente").

Em vez de lembrar de atualizar o principal em cada rota (restaurante, estafeta, trabalhadores de
despacho), um ouvinte do SQLAlchemy recalcula-o sempre que o estado de um sub-pedido muda:

    todos os sub-pedidos ativos "Entregue"      -> "Entregue"
    todos já saíram para entrega ou foram
    entregues (e algum ainda vai a caminho)     -> "Saiu para Entrega"
    algum já saiu de "Pendente" (aceite, em
    preparo, à espera do estafeta…)             -> "Em Preparo"
    senão                                       -> "Pendente"

A entrega conta quando o restaurante carrega em "Enviar para Entrega" ("Saiu para Entrega", entrega
própria) ou quando o estafeta recolhe ("A caminho").

Sub-pedidos "Cancelado" não contam. Estados fora deste ciclo — "PENDING_PAYMENT" (à espera do
pagamento) e "Cancelado" — nunca são mexidos aqui.
"""
from typing import Iterable, Optional

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from core.sql_models import OrderDB, SubOrderDB

# Estados do principal que este módulo pode recalcular (o ciclo normal de um pedido pago).
ESTADOS_SINCRONIZAVEIS = {"Pendente", "Em Preparo", "Saiu para Entrega", "Entregue"}
# Estados de um sub-pedido que ainda não saíram da fila do restaurante.
_NAO_INICIADOS = {"pendente", "pending_payment"}
# Estados de um sub-pedido já a caminho do cliente.
_EM_ENTREGA = {"saiu para entrega", "a caminho", "going_to_customer", "at_customer", "estafeta chegou ao seu endereco"}


def estado_do_pedido(estados_dos_sub_pedidos: Iterable[Optional[str]]) -> Optional[str]:
    """Estado que o pedido principal deve ter, dado o de cada sub-pedido. None se não houver
    nenhum sub-pedido ativo (todos cancelados: quem cancela trata do principal)."""
    ativos = [(s or "").strip() for s in estados_dos_sub_pedidos if (s or "").strip() != "Cancelado"]
    if not ativos:
        return None
    if all(s == "Entregue" for s in ativos):
        return "Entregue"
    if all(s == "Entregue" or s.lower() in _EM_ENTREGA for s in ativos):
        return "Saiu para Entrega"
    if any(s.lower() not in _NAO_INICIADOS for s in ativos):
        return "Em Preparo"
    return "Pendente"


def sincronizar_status_do_pedido(master: OrderDB) -> bool:
    """Põe o estado do pedido principal de acordo com os sub-pedidos. True se mudou."""
    if master is None or master.status not in ESTADOS_SINCRONIZAVEIS:
        return False
    novo = estado_do_pedido(s.status for s in master.sub_orders)
    if novo is None or novo == master.status:
        return False
    print(f"🔁 [Estado] Pedido #{master.id}: {master.status} -> {novo} (acompanha os sub-pedidos)")
    master.status = novo
    return True


@event.listens_for(Session, "before_flush")
def _sincronizar_pedidos_principais(session, flush_context, instances):
    """Antes de gravar: se o estado de algum sub-pedido mudou, recalcula o do seu pedido principal
    (na mesma transação — um único commit grava os dois)."""
    principais = {}
    for obj in session.dirty:
        if isinstance(obj, SubOrderDB) and inspect(obj).attrs.status.history.has_changes():
            principal = obj.master_order
            if principal is not None:
                principais[id(principal)] = principal
    for principal in principais.values():
        sincronizar_status_do_pedido(principal)
