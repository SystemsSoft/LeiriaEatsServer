"""
Ponta a ponta com 2 restaurantes: checkout -> pagamento autorizado -> aceites -> captura e
repasses -> pronto -> despacho -> estafeta recolhe nos dois -> entrega com o código do cliente.

Corre as rotas HTTP reais (order_routes e drivers) e o worker de despacho real contra SQLite em
memória; a Stripe é um dublê que regista cada chamada (sem rede). Em cada passo confere o que a
base de dados guarda e o que cada app mostra (cliente, quadro da gestão).

Além do caminho feliz, tenta abusos pelo caminho e regista as brechas que encontrar em vez de
parar no primeiro erro (ver BRECHAS no fim).

Execução:
    python3 tests/test_ponta_a_ponta.py
"""
import json
import os
import sys
import warnings
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
warnings.filterwarnings("ignore")
os.environ.setdefault("GEMINI_API_KEY", "test-key-nao-usada")
os.environ.setdefault("USE_REDIS", "false")
os.environ["PAGAMENTO_CAPTURA_MANUAL"] = "true"

import stripe
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import api.routes.drivers as drivers
import api.routes.order_routes as order_routes
import core.status_pedido  # noqa: F401 — o principal acompanha os sub-pedidos
import services.courier_notification_service as despacho
from core.database import Base, get_db
from core.sql_models import DeliveryRouteDB, DriverDB, OrderDB, ProductDB, RestaurantDB, RouteStopDB, SubOrderDB

BRECHAS = []
# Brechas já conhecidas e à espera de uma decisão de negócio: aparecem no relatório mas não
# fazem o teste falhar (senão uma brecha NOVA passaria despercebida no meio delas).
CONHECIDAS = []


def brecha(descricao):
    BRECHAS.append(descricao)
    print(f"BRECHA - {descricao}")


def conhecida(descricao):
    CONHECIDAS.append(descricao)
    print(f"CONHECIDA - {descricao}")


# ── Infraestrutura ─────────────────────────────────────────────────────────────────────────────
def _nova_base():
    motor = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=motor)
    return sessionmaker(bind=motor, expire_on_commit=False)


class Obj(dict):
    """Objeto da Stripe: acesso por atributo e por chave."""
    __getattr__ = dict.get


class StripeFalsa:
    def __init__(self):
        self.chamadas = []
        self.pi = {}  # id -> estado

    def _reg(self, nome, **kw):
        self.chamadas.append((nome, kw))

    def __enter__(self):
        self._orig = {}
        alvo = {
            (stripe.Customer, "create"): lambda **kw: (self._reg("Customer.create", **kw), Obj(id="cus_1"))[1],
            (stripe.EphemeralKey, "create"): lambda **kw: (self._reg("EphemeralKey.create", **kw), Obj(secret="ek_1"))[1],
            (stripe.PaymentIntent, "create"): self._pi_create,
            (stripe.PaymentIntent, "capture"): self._pi_capture,
            (stripe.PaymentIntent, "cancel"): self._pi_cancel,
            (stripe.PaymentIntent, "retrieve"): self._pi_retrieve,
            (stripe.Transfer, "create"): lambda **kw: (self._reg("Transfer.create", **kw), Obj(id=f"tr_{len(self.chamadas)}"))[1],
            (stripe.Transfer, "create_reversal"): lambda tid, **kw: (self._reg("Transfer.create_reversal", id=tid, **kw), Obj(id="trr_1"))[1],
            (stripe.Refund, "create"): lambda **kw: (self._reg("Refund.create", **kw), Obj(id="re_1", status="succeeded"))[1],
            (stripe.Webhook, "construct_event"): lambda payload, sig_header, secret: json.loads(payload),
        }
        for (cls, nome), fn in alvo.items():
            self._orig[(cls, nome)] = getattr(cls, nome)
            setattr(cls, nome, fn)
        return self

    def __exit__(self, *exc):
        for (cls, nome), fn in self._orig.items():
            setattr(cls, nome, fn)

    def _pi_create(self, **kw):
        self._reg("PaymentIntent.create", **kw)
        pid = f"pi_{len(self.pi) + 1}"
        self.pi[pid] = Obj(id=pid, status="requires_payment_method", amount=kw.get("amount"),
                           metadata=kw.get("metadata", {}), client_secret="cs_1", latest_charge=None)
        return self.pi[pid]

    def _pi_capture(self, pid, **kw):
        self._reg("PaymentIntent.capture", id=pid, **kw)
        self.pi[pid].update(status="succeeded", latest_charge="ch_1",
                            amount_received=kw.get("amount_to_capture", self.pi[pid]["amount"]))
        return self.pi[pid]

    def _pi_cancel(self, pid, **kw):
        self._reg("PaymentIntent.cancel", id=pid, **kw)
        self.pi[pid].update(status="canceled")
        return self.pi[pid]

    def _pi_retrieve(self, pid, **kw):
        return self.pi[pid]

    def contar(self, nome):
        return [kw for n, kw in self.chamadas if n == nome]


class Mundo:
    """Servidor em memória: base de dados, app FastAPI, Stripe falsa e dados de 2 restaurantes."""

    def __init__(self, entrega_propria_b=False):
        self.Sessao = _nova_base()
        self._orig = (order_routes.SessionLocal, despacho.SessionLocal)
        order_routes.SessionLocal = self.Sessao
        despacho.SessionLocal = self.Sessao
        app = FastAPI()
        app.include_router(order_routes.router)
        app.include_router(drivers.router)

        def _db():
            with self.Sessao() as db:
                yield db

        app.dependency_overrides[get_db] = _db
        self.c = TestClient(app)
        agora = datetime.now(timezone.utc)
        with self.Sessao() as db:
            db.add(RestaurantDB(name="Pizzaria A", category="Pizzaria", login="a", password="x", gid="R-A",
                                status="ACTIVE", license="ATIVO", stripe_account_id="acct_A",
                                stripe_onboarding_completed=True, latitude=39.7440, longitude=-8.8070,
                                use_own_delivery=False))
            db.add(RestaurantDB(name="Sushi B", category="Japonesa", login="b", password="x", gid="R-B",
                                status="ACTIVE", license="ATIVO", stripe_account_id="acct_B",
                                stripe_onboarding_completed=True, latitude=39.7460, longitude=-8.8100,
                                use_own_delivery=entrega_propria_b))
            db.flush()
            ids = {r.gid: r.id for r in db.query(RestaurantDB)}
            db.add(ProductDB(gid="P-A", name="Pizza", description="", price=12.0, category="Pizza", restaurant_id=ids["R-A"]))
            db.add(ProductDB(gid="P-B", name="Sushi", description="", price=18.0, category="Sushi", restaurant_id=ids["R-B"]))
            db.add(DriverDB(gid="D-1", login="d1", password="x", status="ACTIVE", name="Estafeta Um",
                            latitude=39.7450, longitude=-8.8080, last_seen=agora,
                            stripe_account_id="acct_D1", stripe_onboarding_completed=True))
            db.add(DriverDB(gid="D-2", login="d2", password="x", status="ACTIVE", name="Estafeta Dois",
                            latitude=39.9, longitude=-8.9, last_seen=agora,
                            stripe_account_id="acct_D2", stripe_onboarding_completed=True))
            db.commit()

    def fechar(self):
        order_routes.SessionLocal, despacho.SessionLocal = self._orig

    # ── ações das apps ──
    def checkout(self, **extra):
        corpo = {
            "user_id": "U-CLIENTE", "user_name": "Cliente", "user_address": "Rua do Cliente 1",
            "user_phone": "912345678", "tracking_code": "482913577", "delivery_type": "delivery",
            "delivery_latitude": 39.7480, "delivery_longitude": -8.8120,
            # Taxas pela regra da app (e conferidas pelo servidor): A é o principal (cliente a
            # 0,62 km → 1,99 €), B paga a recolha (0,34 km de A → 0,80 €); serviço 5% de 30 € = 1,50 €.
            "total_delivery_fee": 2.79, "total_service_fee": 1.5,
            "sub_orders": [
                {"restaurant_gid": "R-A", "restaurant_name": "Pizzaria A", "restaurant_category": "Pizzaria",
                 "items": [{"product_gid": "P-A", "quantity": 1}], "delivery_fee": 1.99, "base_time": 15},
                {"restaurant_gid": "R-B", "restaurant_name": "Sushi B", "restaurant_category": "Japonesa",
                 "items": [{"product_gid": "P-B", "quantity": 1}], "delivery_fee": 0.80, "base_time": 15},
            ],
        }
        corpo.update(extra)
        return self.c.post("/orders/initiate-checkout", json=corpo)

    def webhook(self, tipo, objeto):
        evento = {"type": tipo, "data": {"object": objeto}}
        return self.c.post("/stripe-webhook", content=json.dumps(evento), headers={"Stripe-Signature": "t=1,v1=x"})

    def pedido(self, order_id):
        with self.Sessao() as db:
            o = db.query(OrderDB).filter_by(id=order_id).one()
            subs = {s.restaurant_gid: s for s in o.sub_orders}
            return o, subs

    def codigo(self, order_id):
        """Código de entrega gerado pelo servidor (o que a app mostra ao cliente)."""
        return self.pedido(order_id)[0].tracking_code

    def estados(self, order_id):
        o, subs = self.pedido(order_id)
        return o.status, {g: s.status for g, s in subs.items()}

    def vista_cliente(self, order_id):
        pedidos = self.c.get("/orders/customer/U-CLIENTE").json()
        p = next(x for x in pedidos if x["id"] == order_id)
        return mostrar_cliente(p["status"], p.get("delivery_type")), {s["restaurant_gid"]: mostrar_cliente(s["status"], None)
                                                                     for s in p.get("sub_orders", [])}

    def vista_restaurante(self, restaurante_gid, order_id):
        """Coluna do quadro da gestão onde o sub-pedido deste pedido aparece (None = some do quadro)."""
        pedidos = self.c.get(f"/orders/{restaurante_gid}").json()
        _, subs = self.pedido(order_id)
        meu = next((x for x in pedidos if x.get("id") == subs[restaurante_gid].id), None)
        if meu is None:
            return "fora da lista"
        return coluna_gestao(meu["status"])

    def aceitar(self, restaurante_gid, order_id):
        _, subs = self.pedido(order_id)
        r1 = self.c.post(f"/orders/sub-order/{subs[restaurante_gid].gid}/accept")
        r2 = self.c.put(f"/orders/sub-order/{subs[restaurante_gid].gid}/status", json={"status": "Em Preparo"})
        return r1, r2

    def pronto(self, restaurante_gid, order_id):
        _, subs = self.pedido(order_id)
        return self.c.post(f"/orders/{subs[restaurante_gid].id}/ready")

    def despachar(self):
        despacho._check_and_notify()

    def rotas(self, motorista="D-1"):
        return self.c.get("/drivers/routes", params={"driver_id": motorista}).json()


# ── O que cada app mostra (réplica das regras das apps) ─────────────────────────────────────
def mostrar_cliente(status, delivery_type):
    """app de pedidos: OrdersScreen.kt getDisplayStatus (versão de 13/11/2026)."""
    if delivery_type == "pickup" and status == "Entregue":
        return "Pronto para Recolha"
    if (status or "").lower() == "em preparo" or status == "Oferta enviada":
        return "Em Preparo"
    return {"A aguardar estafeta": "Estafeta a caminho do restaurante",
            "PENDING_PAYMENT": "A confirmar pagamento"}.get(status, status)


_COLUNAS = {"Novos": ["Pendente"], "Preparando": ["Em Preparo", "Oferta enviada", "A aguardar estafeta"],
            "Entrega": ["Saiu para Entrega", "A caminho"], "Concluídos": ["Entregue", "Cancelado"]}


def coluna_gestao(status):
    """gestão: OrderStatusGroup.dart (versão de 13/11/2026), com a grafia normalizada ao ler."""
    status = "Em Preparo" if status == "Em preparo" else status
    return next((nome for nome, lista in _COLUNAS.items() if status in lista), f"sem coluna ({status})")


def esperar(cond, mensagem):
    if not cond:
        brecha(mensagem)


# ── Cenários ───────────────────────────────────────────────────────────────────────────────
def cenario_caminho_feliz():
    print("\n=== Cenário 1: dois restaurantes, estafeta da plataforma, do checkout à entrega")
    m = Mundo()
    with StripeFalsa() as st:
        r = m.checkout()
        assert r.status_code == 200, r.text
        oid = r.json()["order_id"]
        pi = st.contar("PaymentIntent.create")[0]
        print(f"checkout: PaymentIntent de {pi['amount']} cêntimos, capture_method={pi.get('capture_method')}")
        codigo = m.codigo(oid)
        esperar(codigo and len(codigo) == 9 and codigo.isdigit() and codigo != "482913577",
                f"código de entrega devia ser gerado pelo servidor, ficou {codigo!r}")
        cliente = next(x for x in m.c.get("/orders/customer/U-CLIENTE").json() if x["id"] == oid)
        esperar(cliente.get("tracking_code") == codigo, "a app do cliente não recebe o código gerado pelo servidor")
        assert pi["amount"] == round((12 + 18 + 2.79 + 1.5) * 100), pi["amount"]
        assert m.estados(oid) == ("PENDING_PAYMENT", {"R-A": "PENDING_PAYMENT", "R-B": "PENDING_PAYMENT"})
        coluna = m.vista_restaurante("R-A", oid)
        esperar(coluna == "fora da lista" or coluna.startswith("sem coluna"),
                f"pedido por pagar aparece no quadro do restaurante (coluna: {coluna})")
        print("  cliente vê:", m.vista_cliente(oid)[0])

        pid = list(st.pi)[0]
        st.pi[pid]["status"] = "requires_capture"
        m.webhook("payment_intent.amount_capturable_updated", dict(st.pi[pid]))
        assert m.estados(oid) == ("Pendente", {"R-A": "Pendente", "R-B": "Pendente"}), m.estados(oid)
        print("pagamento autorizado -> cliente vê:", m.vista_cliente(oid)[0], "| gestão A:", m.vista_restaurante("R-A", oid))

        m.aceitar("R-A", oid)
        print("A aceita -> principal:", m.estados(oid), "| cliente:", m.vista_cliente(oid)[0])
        assert m.estados(oid)[0] == "Em Preparo"
        esperar(not st.contar("PaymentIntent.capture"), "capturou o pagamento antes de todos os restaurantes responderem")
        m.aceitar("R-B", oid)
        cap = st.contar("PaymentIntent.capture")
        assert len(cap) == 1, cap
        print(f"B aceita -> captura de {cap[0].get('amount_to_capture')} cêntimos")
        m.webhook("payment_intent.succeeded", dict(st.pi[pid]))
        repasses = {t["destination"]: t["amount"] for t in st.contar("Transfer.create")}
        print("repasses aos restaurantes:", repasses)
        esperar(set(repasses) == {"acct_A", "acct_B"}, f"repasses aos restaurantes incompletos: {repasses}")

        # tentativa: restaurante marca "Entregue" num pedido com estafeta da plataforma
        _, subs = m.pedido(oid)
        r = m.c.put(f"/orders/sub-order/{subs['R-A'].gid}/status", json={"status": "Entregue"})
        esperar(r.status_code == 409, f"restaurante conseguiu marcar 'Entregue' sem estafeta ({r.status_code})")

        m.pronto("R-A", oid)
        m.pronto("R-B", oid)
        m.despachar()
        with m.Sessao() as db:
            rotas = db.query(DeliveryRouteDB).filter_by(master_order_gid=m.pedido(oid)[0].gid).all()
        assert len(rotas) == 1 and rotas[0].status == "OFFERED", [(r.status, r.driver_gid) for r in rotas]
        rota = rotas[0]
        print(f"despacho: 1 rota oferecida a {rota.driver_gid} -> estados {m.estados(oid)} | cliente: {m.vista_cliente(oid)[0]}"
              f" | gestão A: {m.vista_restaurante('R-A', oid)}")

        # tentativas com a rota: outro estafeta a aceitar, cliente a cancelar depois do aceite
        r = m.c.post(f"/drivers/routes/{rota.gid}/accept", params={"driver_id": "D-2"})
        esperar(r.status_code >= 400, f"outro estafeta (D-2) aceitou a rota oferecida a D-1 ({r.status_code})")
        r = m.c.post(f"/drivers/routes/{rota.gid}/accept", params={"driver_id": rota.driver_gid})
        assert r.status_code == 200, r.text
        print("estafeta aceita ->", m.estados(oid), "| cliente:", m.vista_cliente(oid)[0], "| gestão A:", m.vista_restaurante("R-A", oid))
        r = m.c.post(f"/orders/{oid}/cancel")
        esperar(r.status_code == 409, f"cliente cancelou com estafeta a caminho ({r.status_code})")

        with m.Sessao() as db:
            paragens = db.query(RouteStopDB).filter_by(route_gid=rota.gid).order_by(RouteStopDB.sequence).all()
            subs_por_gid = {s.gid: s for s in db.query(SubOrderDB)}
            ordem = [(subs_por_gid[p.sub_order_gid].id, subs_por_gid[p.sub_order_gid].restaurant_gid) for p in paragens]
        r = m.c.post(f"/drivers/routes/{rota.gid}/complete", params={"driver_id": rota.driver_gid}, json={"code": codigo})
        esperar(r.status_code == 409, f"rota concluída sem recolher nada ({r.status_code})")

        primeiro, segundo = ordem
        m.c.post(f"/drivers/routes/{rota.gid}/stops/{primeiro[0]}/arrived", params={"driver_id": rota.driver_gid})
        m.c.post(f"/drivers/routes/{rota.gid}/stops/{primeiro[0]}/picked-up", params={"driver_id": rota.driver_gid})
        print(f"recolhe em {primeiro[1]} ->", m.estados(oid), "| cliente:", m.vista_cliente(oid),
              f"| gestão {primeiro[1]}: {m.vista_restaurante(primeiro[1], oid)}")
        m.c.post(f"/drivers/routes/{rota.gid}/stops/{segundo[0]}/arrived", params={"driver_id": rota.driver_gid})
        m.c.post(f"/drivers/routes/{rota.gid}/stops/{segundo[0]}/picked-up", params={"driver_id": rota.driver_gid})
        print(f"recolhe em {segundo[1]} ->", m.estados(oid), "| cliente:", m.vista_cliente(oid)[0])
        esperar(m.estados(oid)[0] == "Saiu para Entrega", f"com tudo recolhido o principal está {m.estados(oid)[0]!r}")

        r = m.c.post(f"/drivers/routes/{rota.gid}/complete", params={"driver_id": rota.driver_gid}, json={"code": "000000000"})
        esperar(r.status_code == 400, f"entrega concluída com código errado ({r.status_code})")
        r = m.c.post(f"/drivers/routes/{rota.gid}/complete", params={"driver_id": rota.driver_gid},
                     json={"code": f"{codigo[:3]} {codigo[3:6]} {codigo[6:]}"})  # com espaços, como se dita
        assert r.status_code == 200, r.text
        print("entrega com o código ->", m.estados(oid), "| cliente:", m.vista_cliente(oid)[0],
              "| gestão:", m.vista_restaurante("R-A", oid), m.vista_restaurante("R-B", oid))
        assert m.estados(oid) == ("Entregue", {"R-A": "Entregue", "R-B": "Entregue"})
        pagos_estafeta = [t for t in st.contar("Transfer.create") if t["destination"].startswith("acct_D")]
        print("pagamento ao estafeta:", [(t["destination"], t["amount"]) for t in pagos_estafeta])
        esperar(len(pagos_estafeta) == 1, f"estafeta pago {len(pagos_estafeta)} vezes")
        r = m.c.post(f"/drivers/routes/{rota.gid}/complete", params={"driver_id": rota.driver_gid}, json={"code": codigo})
        esperar(len([t for t in st.contar("Transfer.create") if t["destination"].startswith("acct_D")]) == 1,
                "concluir duas vezes pagou o estafeta duas vezes")
    m.fechar()


def cenario_um_recusa():
    print("\n=== Cenário 2: A aceita, B recusa — captura parcial e entrega só de A")
    m = Mundo()
    with StripeFalsa() as st:
        oid = m.checkout().json()["order_id"]
        pid = list(st.pi)[0]
        m.webhook("payment_intent.amount_capturable_updated", dict(st.pi[pid]))
        m.aceitar("R-A", oid)
        _, subs = m.pedido(oid)
        r = m.c.post(f"/orders/sub-order/{subs['R-B'].gid}/decline", json={"reason": "sem stock"})
        assert r.status_code == 200, r.text
        cap = st.contar("PaymentIntent.capture")
        print("estados:", m.estados(oid), "| captura:", cap[0].get("amount_to_capture") if cap else None,
              "| cliente:", m.vista_cliente(oid))
        esperado = round((12 + 1.99 + 1.5) * 100)
        esperar(cap and cap[0].get("amount_to_capture") == esperado,
                f"captura parcial devia ser {esperado} (pizza + entrega de A + serviço), foi "
                f"{cap[0].get('amount_to_capture') if cap else None}")
        m.webhook("payment_intent.succeeded", dict(st.pi[pid]))
        esperar("acct_B" not in [t["destination"] for t in st.contar("Transfer.create")], "restaurante que recusou recebeu repasse")
        m.pronto("R-A", oid)
        m.despachar()
        rotas = m.rotas()
        print("rotas oferecidas a D-1:", [(x["status"], len(x.get("stops", []))) for x in rotas])
        esperar(len(rotas) == 1 and len(rotas[0].get("stops", [])) == 1, "a rota devia ter só a paragem de A")
        if rotas:
            rota = rotas[0]
            m.c.post(f"/drivers/routes/{rota['route_gid']}/accept", params={"driver_id": "D-1"})
            for p in rota.get("stops", []):
                m.c.post(f"/drivers/routes/{rota['route_gid']}/stops/{p['sub_order_id']}/picked-up", params={"driver_id": "D-1"})
            print("recolhido ->", m.estados(oid), "| cliente:", m.vista_cliente(oid)[0])
            r = m.c.post(f"/drivers/routes/{rota['route_gid']}/complete", params={"driver_id": "D-1"}, json={"code": m.codigo(oid)})
            print("entregue ->", r.status_code, m.estados(oid), "| cliente:", m.vista_cliente(oid)[0])
            esperar(m.estados(oid)[0] == "Entregue", f"principal ficou {m.estados(oid)[0]!r} com A entregue e B recusado")
    m.fechar()


def cenario_entrega_propria_misturada():
    print("\n=== Cenário 3: A usa estafeta da plataforma, B faz entrega própria")
    m = Mundo(entrega_propria_b=True)
    with StripeFalsa() as st:
        oid = m.checkout().json()["order_id"]
        pid = list(st.pi)[0]
        m.webhook("payment_intent.amount_capturable_updated", dict(st.pi[pid]))
        m.aceitar("R-A", oid)
        m.aceitar("R-B", oid)
        m.webhook("payment_intent.succeeded", dict(st.pi[pid]))
        _, subs = m.pedido(oid)
        r = m.c.put(f"/orders/sub-order/{subs['R-B'].gid}/status", json={"status": "Saiu para Entrega"})
        print("B (entrega própria) sai para entrega:", r.status_code, "->", m.estados(oid), "| cliente:", m.vista_cliente(oid)[0])
        m.pronto("R-A", oid)
        m.despachar()
        rotas = m.rotas()
        esperar(len(rotas) == 1 and len(rotas[0].get("stops", [])) == 1,
                f"o despacho devia levar só A: {[(len(x.get('stops', []))) for x in rotas]}")
        r = m.c.put(f"/orders/sub-order/{subs['R-B'].gid}/status", json={"status": "Entregue"})
        print("B entrega:", r.status_code, "->", m.estados(oid), "| cliente:", m.vista_cliente(oid)[0])
        esperar(m.estados(oid)[0] != "Entregue", "pedido dado como entregue com A ainda por entregar")
        if rotas:
            rota = rotas[0]
            m.c.post(f"/drivers/routes/{rota['route_gid']}/accept", params={"driver_id": "D-1"})
            for p in rota.get("stops", []):
                m.c.post(f"/drivers/routes/{rota['route_gid']}/stops/{p['sub_order_id']}/picked-up", params={"driver_id": "D-1"})
            r = m.c.post(f"/drivers/routes/{rota['route_gid']}/complete", params={"driver_id": "D-1"}, json={"code": m.codigo(oid)})
            print("A entregue pelo estafeta:", r.status_code, "->", m.estados(oid), "| cliente:", m.vista_cliente(oid)[0])
            esperar(m.estados(oid)[0] == "Entregue", f"principal ficou {m.estados(oid)[0]!r} com tudo entregue")
        pagos = [t for t in st.contar("Transfer.create")]
        print("transferências:", [(t["destination"], t["amount"]) for t in pagos])
    m.fechar()


def cenario_abusos_no_checkout():
    print("\n=== Cenário 4: abusos no checkout")
    m = Mundo()
    with StripeFalsa() as st:
        r = m.checkout(total_delivery_fee=0, total_service_fee=0,
                       sub_orders=[{"restaurant_gid": "R-A", "restaurant_name": "Pizzaria A", "restaurant_category": "Pizzaria",
                                    "items": [{"product_gid": "P-A", "quantity": 1}], "delivery_fee": 0, "base_time": 15},
                                   {"restaurant_gid": "R-B", "restaurant_name": "Sushi B", "restaurant_category": "Japonesa",
                                    "items": [{"product_gid": "P-B", "quantity": 1}], "delivery_fee": 0, "base_time": 15}])
        if r.status_code == 200:
            valor = st.contar("PaymentIntent.create")[-1]["amount"]
            brecha(f"checkout aceita taxas de entrega e de serviço a 0 vindas da app: cobrou {valor} cêntimos")
        else:
            print(f"  taxas a 0 vindas da app: recusadas ({r.status_code}: {r.json().get('detail')})")
        r = m.checkout(total_delivery_fee=-10, sub_orders=[
            {"restaurant_gid": "R-A", "restaurant_name": "Pizzaria A", "restaurant_category": "Pizzaria",
             "items": [{"product_gid": "P-A", "quantity": 1}], "delivery_fee": -10, "base_time": 15}])
        if r.status_code == 200:
            brecha(f"checkout aceita taxa de entrega negativa (cobrou {st.contar('PaymentIntent.create')[-1]['amount']} cêntimos)")
        else:
            print(f"  taxa negativa: recusada ({r.status_code})")
        r = m.checkout(delivery_latitude=None, delivery_longitude=None, total_delivery_fee=0, sub_orders=[
            {"restaurant_gid": "R-A", "restaurant_name": "Pizzaria A", "restaurant_category": "Pizzaria",
             "items": [{"product_gid": "P-A", "quantity": 1}], "delivery_fee": 0, "base_time": 15}],
            total_service_fee=0.6)
        if r.status_code == 200:
            brecha("entrega sem coordenadas do cliente aceite com taxa 0")
        else:
            print(f"  entrega sem coordenadas: recusada ({r.status_code}: {r.json().get('detail')})")
        r = m.checkout(tracking_code="")
        if r.status_code == 200:
            oid = r.json()["order_id"]
            pid = list(st.pi)[-1]
            m.webhook("payment_intent.amount_capturable_updated", dict(st.pi[pid]))
            m.aceitar("R-A", oid)
            m.aceitar("R-B", oid)
            m.webhook("payment_intent.succeeded", dict(st.pi[pid]))
            m.pronto("R-A", oid)
            m.pronto("R-B", oid)
            m.despachar()
            rota = next((x for x in m.rotas() if False), None) or \
                (m.rotas()[-1] if m.rotas() else None)
            if rota:
                m.c.post(f"/drivers/routes/{rota['route_gid']}/accept", params={"driver_id": "D-1"})
                for p in rota.get("stops", []):
                    m.c.post(f"/drivers/routes/{rota['route_gid']}/stops/{p['sub_order_id']}/picked-up", params={"driver_id": "D-1"})
                r = m.c.post(f"/drivers/routes/{rota['route_gid']}/complete", params={"driver_id": "D-1"}, json={"code": "qualquer"})
                if r.status_code == 200:
                    brecha("pedido sem código de entrega (tracking_code vazio vindo da app) é concluído com qualquer código")
                else:
                    print(f"  código vazio vindo da app: o servidor gerou {m.codigo(oid)!r} e recusou 'qualquer' ({r.status_code})")
        r = m.checkout(sub_orders=[{"restaurant_gid": "R-A", "restaurant_name": "Pizzaria A", "restaurant_category": "Pizzaria",
                                    "items": [{"product_gid": "P-B", "quantity": 1}], "delivery_fee": 1.75, "base_time": 15}])
        if r.status_code == 200:
            brecha("checkout aceita, no sub-pedido de A, um produto que é do restaurante B (o repasse vai para A)")
        else:
            print(f"  produto de B no pedido de A: recusado ({r.status_code}: {r.json().get('detail')})")
        r = m.checkout(sub_orders=[{"restaurant_gid": "R-A", "restaurant_name": "Pizzaria A", "restaurant_category": "Pizzaria",
                                    "items": [{"product_gid": "P-A", "quantity": -2}], "delivery_fee": 1.75, "base_time": 15}])
        if r.status_code == 200:
            brecha(f"checkout aceita quantidade negativa (cobrou {st.contar('PaymentIntent.create')[-1]['amount']} cêntimos)")
        else:
            print(f"  quantidade negativa: recusada ({r.status_code})")
        with m.Sessao() as db:
            lixo = db.query(OrderDB).count()
        print(f"  pedidos criados na base de dados ao longo dos abusos: {lixo} (os recusados não devem deixar pedidos)")
    m.fechar()


if __name__ == "__main__":
    for cenario in (cenario_caminho_feliz, cenario_um_recusa, cenario_entrega_propria_misturada, cenario_abusos_no_checkout):
        try:
            cenario()
        except AssertionError as e:
            brecha(f"{cenario.__name__} parou numa verificação: {e}")
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            brecha(f"{cenario.__name__} rebentou: {type(e).__name__}: {e}")
    print(f"\n{len(BRECHAS)} brecha(s) nova(s):")
    for b in BRECHAS:
        print(" -", b)
    print(f"{len(CONHECIDAS)} conhecida(s), à espera de decisão:")
    for b in CONHECIDAS:
        print(" -", b)
    sys.exit(1 if BRECHAS else 0)
