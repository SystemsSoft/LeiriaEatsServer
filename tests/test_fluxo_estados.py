"""
Regras do fluxo de estados (revisão de 13/11/2026), com SQLite em memória e as rotas reais:
- o restaurante só grava estados do seu lado, e não "Saiu para Entrega"/"Entregue" em entregas
  feitas por estafeta da plataforma;
- não se cancela (cliente ou restaurante) com estafeta atribuído ou a comida a caminho;
- cancelar com uma oferta a estafetas pendente retira a oferta.

Execução:
    python3 tests/test_fluxo_estados.py
"""
import os
import sys
import warnings

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
warnings.filterwarnings("ignore")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import api.routes.order_routes as order_routes
import core.status_pedido  # noqa: F401 — o principal acompanha os sub-pedidos
from core.database import Base, get_db
from core.sql_models import DeliveryRouteDB, OrderDB, RestaurantDB, SubOrderDB

motor = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=motor)
Sessao = sessionmaker(bind=motor)

with Sessao() as db:
    db.add(RestaurantDB(name="Plataforma", category="X", login="p", password="x", gid="R-PLAT", use_own_delivery=False))
    db.add(RestaurantDB(name="Entrega própria", category="X", login="o", password="x", gid="R-PROP", use_own_delivery=True))
    db.commit()

app = FastAPI()
app.include_router(order_routes.router)


def _db():
    with Sessao() as db:
        yield db


app.dependency_overrides[get_db] = _db
c = TestClient(app)
_n = [0]


def _pedido(restaurante="R-PLAT", tipo="delivery", estado_sub="Em Preparo", estafeta=None):
    _n[0] += 1
    gid = f"mst_{_n[0]}"
    with Sessao() as db:
        db.add(OrderDB(gid=gid, customer_name="C", delivery_address="Rua", status="Pendente", total=10.0,
                       user_id="U", delivery_type=tipo))
        db.commit()
        db.add(SubOrderDB(gid=f"sub_{_n[0]}", master_order_gid=gid, restaurant_gid=restaurante,
                          status=estado_sub, total=10.0, driver_gid=estafeta))
        db.commit()
        pedido_id = db.query(OrderDB).filter_by(gid=gid).one().id
    return gid, f"sub_{_n[0]}", pedido_id


def _estado(sub_gid):
    with Sessao() as db:
        s = db.query(SubOrderDB).filter_by(gid=sub_gid).one()
        return s.status, s.master_order.status


def _por(sub_gid, estado):
    return c.put(f"/orders/sub-order/{sub_gid}/status", json={"status": estado})


def teste_restaurante_so_grava_estados_do_seu_lado():
    _, sub, _ = _pedido()
    assert _por(sub, "A caminho").status_code == 400
    assert _por(sub, "qualquer coisa").status_code == 400
    assert _por(sub, "Em Preparo").status_code == 200
    print("OK  - estados desconhecidos ou do estafeta são recusados (400)")


def teste_entrega_da_plataforma_e_do_estafeta():
    _, sub, _ = _pedido("R-PLAT", "delivery")
    for estado in ("Saiu para Entrega", "Entregue"):
        r = _por(sub, estado)
        assert r.status_code == 409 and "estafeta" in r.json()["detail"], r.text
    assert _estado(sub)[0] == "Em Preparo"  # continua despachável

    _, sub, _ = _pedido("R-PROP", "delivery")  # entrega própria: o restaurante marca
    assert _por(sub, "Saiu para Entrega").status_code == 200
    assert _estado(sub) == ("Saiu para Entrega", "Saiu para Entrega")
    assert _por(sub, "Entregue").status_code == 200
    assert _estado(sub) == ("Entregue", "Entregue")

    _, sub, _ = _pedido("R-PLAT", "pickup")  # recolha no balcão: o restaurante marca
    assert _por(sub, "Entregue").status_code == 200
    print("OK  - 'Saiu para Entrega'/'Entregue' só do restaurante em entrega própria ou recolha; com estafeta da plataforma dá 409")


def teste_cancelamento_com_estafeta_ou_a_caminho():
    for estado, estafeta in (("A aguardar estafeta", "DRV1"), ("A caminho", "DRV1"), ("Em Preparo", "DRV1"),
                             ("Saiu para Entrega", None)):
        _, sub, pedido_id = _pedido("R-PROP", "delivery", estado, estafeta)
        r = c.post(f"/orders/{pedido_id}/cancel")
        assert r.status_code == 409, (estado, r.status_code, r.text)
        assert _por(sub, "Cancelado").status_code == 409, estado  # restaurante também não
        assert _estado(sub)[0] == estado
    print("OK  - com estafeta atribuído ou a caminho não se cancela (cliente nem restaurante): 409")


def teste_cancelar_retira_oferta_pendente():
    gid, sub, pedido_id = _pedido("R-PLAT", "delivery", "Oferta enviada")
    with Sessao() as db:
        db.add(DeliveryRouteDB(gid="rt_1", master_order_gid=gid, status="OFFERED"))
        db.commit()
    r = c.post(f"/orders/{pedido_id}/cancel")
    assert r.status_code == 200, r.text
    with Sessao() as db:
        assert db.query(DeliveryRouteDB).filter_by(gid="rt_1").one().status == "CANCELLED"
    assert _estado(sub) == ("Cancelado", "Cancelado")
    print("OK  - cancelar com oferta a estafetas por aceitar retira a oferta (rota CANCELLED)")


if __name__ == "__main__":
    teste_restaurante_so_grava_estados_do_seu_lado()
    teste_entrega_da_plataforma_e_do_estafeta()
    teste_cancelamento_com_estafeta_ou_a_caminho()
    teste_cancelar_retira_oferta_pendente()
    print("\nTodos os testes do fluxo de estados passaram.")
