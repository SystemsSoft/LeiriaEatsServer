"""
O estado do pedido principal acompanha os sub-pedidos (core/status_pedido.py), com SQLite em memória.

Execução:
    python3 tests/test_status_pedido.py
"""
import os
import sys
import warnings

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
warnings.filterwarnings("ignore")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import core.status_pedido as sp  # regista o ouvinte
from core.database import Base
from core.sql_models import OrderDB, SubOrderDB

motor = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=motor)
Sessao = sessionmaker(bind=motor)


def _pedido(db, gid, status="Pendente", subs=("Pendente",)):
    db.add(OrderDB(gid=gid, customer_name="C", delivery_address="Rua", status=status, total=10.0, user_id="U"))
    db.commit()
    for i, estado in enumerate(subs):
        db.add(SubOrderDB(gid=f"{gid}_S{i}", master_order_gid=gid, status=estado, total=5.0))
    db.commit()


def _principal(db, gid):
    db.expire_all()
    return db.query(OrderDB).filter_by(gid=gid).one().status


def _mudar(db, sub_gid, estado):
    db.query(SubOrderDB).filter_by(gid=sub_gid).one().status = estado
    db.commit()


def teste_funcao_pura():
    f = sp.estado_do_pedido
    assert f(["Pendente"]) == "Pendente" and f(["PENDING_PAYMENT"]) == "Pendente"
    assert f(["Em Preparo"]) == f(["Em preparo"]) == f(["Oferta enviada"]) == f(["A aguardar estafeta"]) == "Em Preparo"
    assert f(["Saiu para Entrega"]) == f(["A caminho"]) == f(["Saiu para Entrega", "Entregue"]) == "Saiu para Entrega"
    assert f(["Saiu para Entrega", "Em Preparo"]) == "Em Preparo"  # o outro restaurante ainda prepara
    assert f(["Entregue"]) == "Entregue" and f(["Entregue", "Cancelado"]) == "Entregue"
    assert f(["Entregue", "Pendente"]) == "Em Preparo" and f(["Pendente", "Em Preparo"]) == "Em Preparo"
    assert f(["Cancelado"]) is None and f([]) is None
    print("OK  - regra: todos entregues, algum já em andamento, ainda na fila, cancelados não contam")


def teste_o_principal_acompanha_o_restaurante_e_o_estafeta():
    with Sessao() as db:
        _pedido(db, "P1")
        _mudar(db, "P1_S0", "Em Preparo")  # o que a gestão faz logo a seguir ao aceite
        assert _principal(db, "P1") == "Em Preparo"
        _mudar(db, "P1_S0", "Saiu para Entrega")  # botão "Enviar para Entrega" da gestão
        assert _principal(db, "P1") == "Saiu para Entrega"
        _mudar(db, "P1_S0", "A caminho")  # estafeta recolheu
        assert _principal(db, "P1") == "Saiu para Entrega"
        _mudar(db, "P1_S0", "Entregue")
        assert _principal(db, "P1") == "Entregue"
        _mudar(db, "P1_S0", "Em Preparo")  # reset de entrega: volta atrás
        assert _principal(db, "P1") == "Em Preparo"
    print("OK  - principal: Pendente -> Em Preparo -> Saiu para Entrega -> Entregue e de volta quando a entrega é reposta")


def teste_varios_restaurantes():
    with Sessao() as db:
        _pedido(db, "P2", subs=("Pendente", "Pendente"))
        _mudar(db, "P2_S0", "Em Preparo")
        assert _principal(db, "P2") == "Em Preparo"
        _mudar(db, "P2_S0", "Entregue")
        assert _principal(db, "P2") == "Em Preparo"  # falta o outro
        _mudar(db, "P2_S1", "Cancelado")
        assert _principal(db, "P2") == "Entregue"  # o cancelado não conta
    print("OK  - vários restaurantes: só fica Entregue quando todos os ativos entregaram")


def teste_estados_fora_do_ciclo_nao_sao_mexidos():
    with Sessao() as db:
        _pedido(db, "P3", status="PENDING_PAYMENT", subs=("PENDING_PAYMENT",))
        _mudar(db, "P3_S0", "Em Preparo")
        assert _principal(db, "P3") == "PENDING_PAYMENT"
        _pedido(db, "P4", status="Cancelado", subs=("Cancelado",))
        _mudar(db, "P4_S0", "Em Preparo")
        assert _principal(db, "P4") == "Cancelado"
        # pagamento confirmado: principal e sub passam a Pendente na mesma transação
        _pedido(db, "P5", status="PENDING_PAYMENT", subs=("PENDING_PAYMENT",))
        pedido = db.query(OrderDB).filter_by(gid="P5").one()
        pedido.status = "Pendente"
        pedido.sub_orders[0].status = "Pendente"
        db.commit()
        assert _principal(db, "P5") == "Pendente"
    print("OK  - PENDING_PAYMENT e Cancelado não são mexidos; a confirmação do pagamento continua a dar Pendente")


if __name__ == "__main__":
    teste_funcao_pura()
    teste_o_principal_acompanha_o_restaurante_e_o_estafeta()
    teste_varios_restaurantes()
    teste_estados_fora_do_ciclo_nao_sao_mexidos()
    print("\nTodos os testes do estado do pedido passaram.")
