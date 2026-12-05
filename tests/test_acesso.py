"""
Revisão de segurança de 02/12/2026 — tokens de acesso (core/acesso.py) nas rotas do restaurante,
do estafeta e do cliente, cartões guardados só com o token, upload só de imagens.

Execução:
    python3 tests/test_acesso.py
"""
import io
import os
import sys
import time
import warnings

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
warnings.filterwarnings("ignore")
os.environ["AUTH_SECRET"] = "segredo-de-teste"
os.environ.setdefault("GEMINI_API_KEY", "test-key-nao-usada")
os.environ.setdefault("USE_REDIS", "false")
for _tipo in ("RESTAURANTE", "ESTAFETA", "CLIENTE"):
    os.environ.pop(f"AUTH_OBRIGATORIA_{_tipo}", None)

import stripe
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import api.routes.auth_routes as auth_routes
import api.routes.cliente_routes as cliente_routes
import api.routes.company_routes as company_routes
import api.routes.drivers as drivers
import api.routes.order_routes as order_routes
import api.routes.product_routes as product_routes
import api.routes.upload_routes as upload_routes
from core import acesso, senhas
from core.database import Base, get_db
from core.sql_models import DriverDB, OrderDB, ProductDB, RestaurantDB, SavedPaymentMethodDB

motor = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=motor)
Sessao = sessionmaker(bind=motor, expire_on_commit=False)

app = FastAPI()
for r in (auth_routes, cliente_routes, company_routes, drivers, order_routes, product_routes, upload_routes):
    app.include_router(r.router)


def _db():
    with Sessao() as db:
        yield db


app.dependency_overrides[get_db] = _db
c = TestClient(app)


class Obj(dict):
    __getattr__ = dict.get


with Sessao() as db:
    db.add(RestaurantDB(name="Pizzaria A", category="Pizzaria", login="a", password=senhas.gerar_hash("senha-a"),
                        gid="R-A", status="ACTIVE", license="ATIVO", stripe_account_id="acct_A",
                        stripe_onboarding_completed=True, latitude=39.744, longitude=-8.807))
    db.add(RestaurantDB(name="Sushi B", category="Japonesa", login="b", password=senhas.gerar_hash("senha-b"),
                        gid="R-B", status="ACTIVE", license="ATIVO", stripe_account_id="acct_B",
                        stripe_onboarding_completed=True, latitude=39.746, longitude=-8.810))
    db.flush()
    ida = db.query(RestaurantDB).filter_by(gid="R-A").one().id
    db.add(ProductDB(gid="P-A", name="Pizza", description="", price=12.0, category="Pizza", restaurant_id=ida))
    db.add(DriverDB(gid="D-1", login="d1", password=senhas.gerar_hash("senha-d1"), status="ACTIVE", name="Um"))
    db.add(DriverDB(gid="D-2", login="d2", password=senhas.gerar_hash("senha-d2"), status="ACTIVE", name="Dois"))
    db.commit()


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _login_restaurante(login, senha):
    r = c.post("/login", json={"login": login, "password": senha})
    assert r.status_code == 200 and r.json()["token"], r.text
    return r.json()["token"]


class _Flag:
    """Liga AUTH_OBRIGATORIA_<tipo> só dentro do bloco."""
    def __init__(self, tipo):
        self.nome = f"AUTH_OBRIGATORIA_{tipo}"

    def __enter__(self):
        os.environ[self.nome] = "true"

    def __exit__(self, *exc):
        os.environ.pop(self.nome, None)


def teste_token_assinado_tipo_e_prazo():
    t = acesso.emitir(acesso.RESTAURANTE, "R-A", "v1")
    assert acesso.ler(t)["s"] == "R-A"
    corpo, assinatura = t.split(".")
    assert acesso.ler(corpo + "." + assinatura[:-2] + "xx") is None, "assinatura adulterada aceite"
    assert acesso.ler("lixo") is None and acesso.ler(None) is None
    antigo = acesso._VALIDADE_DIAS[acesso.RESTAURANTE]
    acesso._VALIDADE_DIAS[acesso.RESTAURANTE] = -1
    try:
        assert acesso.ler(acesso.emitir(acesso.RESTAURANTE, "R-A")) is None, "token expirado aceite"
    finally:
        acesso._VALIDADE_DIAS[acesso.RESTAURANTE] = antigo
    print("OK  - token: assinatura conferida, adulterado e expirado recusados")


def teste_painel_stripe_so_para_o_dono():
    criados = []
    orig = (stripe.Account.retrieve, stripe.Account.create_login_link)
    stripe.Account.retrieve = lambda acc: Obj(details_submitted=True, charges_enabled=True, payouts_enabled=True)
    stripe.Account.create_login_link = lambda acc: (criados.append(acc), Obj(url=f"https://stripe/{acc}"))[1]
    try:
        token_b = _login_restaurante("b", "senha-b")
        r = c.get("/connect/dashboard/R-A", headers=_bearer(token_b))
        assert r.status_code == 403 and not criados, (r.status_code, criados)
        r = c.get("/connect/dashboard/R-A", headers=_bearer("token-falso"))
        assert r.status_code == 401
        token_a = _login_restaurante("a", "senha-a")
        r = c.get("/connect/dashboard/R-A", headers=_bearer(token_a))
        assert r.status_code == 200 and criados == ["acct_A"], r.text
        # transição: sem token passa enquanto a flag estiver desligada; com ela ligada, 401
        assert c.get("/connect/dashboard/R-A").status_code == 200
        with _Flag("RESTAURANTE"):
            assert c.get("/connect/dashboard/R-A").status_code == 401
            assert c.get("/connect/dashboard/R-A", headers=_bearer(token_a)).status_code == 200
    finally:
        stripe.Account.retrieve, stripe.Account.create_login_link = orig
    print("OK  - painel Stripe: outro restaurante 403, token falso 401, sem token só durante a transição")


def teste_mudar_senha_invalida_token():
    token_a = _login_restaurante("a", "senha-a")
    with Sessao() as db:
        db.query(RestaurantDB).filter_by(gid="R-A").one().password = senhas.gerar_hash("senha-nova")
        db.commit()
    r = c.get("/restaurant/R-A/courier-preference", headers=_bearer(token_a))
    assert r.status_code == 401, r.status_code
    token_novo = _login_restaurante("a", "senha-nova")
    assert c.get("/restaurant/R-A/courier-preference", headers=_bearer(token_novo)).status_code == 200
    print("OK  - mudar a senha do restaurante invalida os tokens anteriores")


def teste_cardapio_e_pedidos_do_restaurante():
    token_b = _login_restaurante("b", "senha-b")
    r = c.delete("/product/P-A", headers=_bearer(token_b))
    assert r.status_code == 403, r.status_code
    r = c.get("/orders/R-A", headers=_bearer(token_b))
    assert r.status_code == 403, r.status_code
    r = c.get("/restaurant/R-A/finance-summary", headers=_bearer(token_b))
    assert r.status_code == 403, r.status_code
    r = c.post("/product", headers=_bearer(token_b), json={"name": "X", "description": "", "price": -5,
                                                         "category": "Pizza", "restaurant_gid": "R-B"})
    assert r.status_code == 422, "preço negativo aceite"
    print("OK  - produtos, quadro de pedidos e finanças de A recusados com o token de B; preço negativo 422")


def teste_estafeta_so_com_o_seu_token():
    r = c.post("/drivers/login", json={"login": "d2", "password": "senha-d2"})
    token_d2 = r.json()["token"]
    r = c.post("/drivers/location", params={"driver_id": "D-1"}, headers=_bearer(token_d2),
               json={"latitude": 1.0, "longitude": 2.0})
    assert r.status_code == 403, r.status_code
    r = c.post("/drivers/D-1/fcm-token", headers=_bearer(token_d2), json={"token": "roubado"})
    assert r.status_code == 403, r.status_code
    r = c.post("/drivers/location", params={"driver_id": "D-2"}, headers=_bearer(token_d2),
               json={"latitude": 1.0, "longitude": 2.0})
    assert r.status_code == 200, r.text
    with _Flag("ESTAFETA"):
        r = c.get("/drivers/routes", params={"driver_id": "D-1"})
        assert r.status_code == 401, r.status_code
    print("OK  - estafeta: localização e token de push de outro estafeta recusados (403); sem token 401 com a flag")


def teste_registo_do_cliente_e_id_antigo():
    r = c.post("/clientes/registo", json={})
    novo = r.json()
    assert novo["user_id"].startswith("C-") and acesso.ler(novo["token"])["s"] == novo["user_id"], novo
    r = c.post("/clientes/registo", json={"id_antigo": "U-12345"})
    assert r.json()["user_id"] == "U-12345" and r.json()["manteve_id_antigo"], r.text
    r = c.post("/clientes/registo", json={"id_antigo": "U-12345"})  # 2.º aparelho com o mesmo id
    assert r.json()["user_id"] != "U-12345" and not r.json()["manteve_id_antigo"], r.text
    r = c.post("/clientes/registo", json={"id_antigo": "R-A"})  # só o formato antigo pode ser reclamado
    assert r.json()["user_id"].startswith("C-")
    print("OK  - cliente: id novo aleatório; id antigo 'U-xxxxx' reclamado uma única vez")


def teste_cartoes_guardados_so_com_o_token():
    token = c.post("/clientes/registo", json={"id_antigo": "U-55555"}).json()["token"]
    with Sessao() as db:
        db.add(SavedPaymentMethodDB(user_id="U-55555", stripe_customer_id="cus_vitima",
                                    stripe_payment_method_id="pm_1", card_brand="visa", card_last4="4242"))
        db.commit()
    assert c.get("/users/U-55555/saved-payment-methods").json()["methods"] == []
    assert c.get("/users/U-55555/saved-payment-methods", headers=_bearer(token)).json()["methods"]
    outro = c.post("/clientes/registo", json={}).json()["token"]
    assert c.get("/users/U-55555/saved-payment-methods", headers=_bearer(outro)).json()["methods"] == []
    assert c.delete("/users/U-55555/saved-payment-methods/1").status_code == 401

    # checkout em nome da vítima: sem o token dela, NÃO recebe o cliente Stripe dela
    chamadas = []
    orig = (stripe.Customer.create, stripe.EphemeralKey.create, stripe.PaymentIntent.create)
    stripe.Customer.create = lambda **kw: (chamadas.append(("Customer", kw)), Obj(id="cus_novo"))[1]
    stripe.EphemeralKey.create = lambda **kw: (chamadas.append(("Ephemeral", kw)), Obj(secret="ek"))[1]
    stripe.PaymentIntent.create = lambda **kw: (chamadas.append(("PI", kw)), Obj(id="pi_1", client_secret="cs"))[1]
    corpo = {"user_id": "U-55555", "user_name": "Atacante", "user_address": "Rua X", "user_phone": "9",
             "delivery_type": "pickup", "total_delivery_fee": 0, "total_service_fee": 0.6,
             "sub_orders": [{"restaurant_gid": "R-A", "restaurant_name": "Pizzaria A", "restaurant_category": "Pizzaria",
                             "items": [{"product_gid": "P-A", "quantity": 1}], "delivery_fee": 0, "base_time": 15}]}
    try:
        r = c.post("/orders/initiate-checkout", json=corpo)
        assert r.status_code == 200, r.text
        ek = [kw for n, kw in chamadas if n == "Ephemeral"][-1]
        assert ek["customer"] == "cus_novo", f"ephemeral key do cliente da vítima: {ek}"
        r = c.post("/orders/initiate-checkout", json=corpo, headers=_bearer(token))
        ek = [kw for n, kw in chamadas if n == "Ephemeral"][-1]
        assert r.status_code == 200 and ek["customer"] == "cus_vitima", ek
    finally:
        stripe.Customer.create, stripe.EphemeralKey.create, stripe.PaymentIntent.create = orig
    print("OK  - cartões guardados e cliente Stripe só com o token do próprio cliente")


def teste_reclamar_id_antigo_nao_herda_cartoes():
    def _cartoes():
        with Sessao() as db:
            return [m.stripe_payment_method_id for m in
                    db.query(SavedPaymentMethodDB).filter_by(user_id="U-88888").all()]

    def _gravar(pm):
        with Sessao() as db:
            db.add(SavedPaymentMethodDB(user_id="U-88888", stripe_customer_id="cus_antigo",
                                        stripe_payment_method_id=pm, card_brand="visa", card_last4="4242"))
            db.commit()

    _gravar("pm_antes")
    r = c.post("/clientes/registo", json={"id_antigo": "U-88888"}).json()
    assert r["user_id"] == "U-88888" and _cartoes() == [], (r, _cartoes())
    token = r["token"]
    _gravar("pm_depois")
    c.post("/clientes/registo", json={"id_antigo": "U-88888"})  # reclamação recusada não apaga nada
    assert _cartoes() == ["pm_depois"], _cartoes()

    intents = []
    orig = (stripe.Customer.create, stripe.EphemeralKey.create, stripe.PaymentIntent.create)
    stripe.Customer.create = lambda **kw: Obj(id="cus_novo")
    stripe.EphemeralKey.create = lambda **kw: Obj(secret="ek")
    stripe.PaymentIntent.create = lambda **kw: (intents.append(kw), Obj(id="pi_g", client_secret="cs"))[1]
    corpo = {"user_id": "U-88888", "user_name": "C", "user_address": "Rua Z", "user_phone": "9",
             "delivery_type": "pickup", "total_delivery_fee": 0, "total_service_fee": 0.6,
             "save_payment_method": True,
             "sub_orders": [{"restaurant_gid": "R-A", "restaurant_name": "Pizzaria A", "restaurant_category": "Pizzaria",
                             "items": [{"product_gid": "P-A", "quantity": 1}], "delivery_fee": 0, "base_time": 15}]}
    try:
        assert c.post("/orders/initiate-checkout", json=corpo).status_code == 200
        assert intents[-1]["metadata"]["save_payment_method"] == "false", intents[-1]
        assert "setup_future_usage" not in intents[-1], intents[-1]
        assert c.post("/orders/initiate-checkout", json=corpo, headers=_bearer(token)).status_code == 200
        assert intents[-1]["metadata"]["save_payment_method"] == "true", intents[-1]
        assert intents[-1]["setup_future_usage"] == "off_session", intents[-1]
    finally:
        stripe.Customer.create, stripe.EphemeralKey.create, stripe.PaymentIntent.create = orig
    print("OK  - id antigo reclamado não herda cartões; só se guarda cartão com o token")


def teste_guardar_cartao_do_pagamento():
    from api.routes.order_routes import _guardar_cartao_do_pagamento
    orig = stripe.PaymentIntent.retrieve
    stripe.PaymentIntent.retrieve = lambda pid, **kw: Obj(
        id=pid, customer="cus_x",
        payment_method=Obj(id="pm_novo", type="card",
                           card=Obj(brand="visa", last4="4242", exp_month=12, exp_year=2030)))
    try:
        with Sessao() as db:
            base = {"id": "pi_card", "customer": "cus_x"}
            # sem opt-in → não grava
            _guardar_cartao_do_pagamento({**base, "metadata": {"user_id": "U-CARD", "save_payment_method": "false"}}, db)
            assert db.query(SavedPaymentMethodDB).filter_by(user_id="U-CARD").count() == 0
            # com opt-in → grava e o 1.º fica favorito
            _guardar_cartao_do_pagamento({**base, "metadata": {"user_id": "U-CARD", "save_payment_method": "true"}}, db)
            m = db.query(SavedPaymentMethodDB).filter_by(user_id="U-CARD").all()
            assert len(m) == 1 and m[0].card_last4 == "4242" and m[0].is_favorite is True, m
            # idempotente
            _guardar_cartao_do_pagamento({**base, "metadata": {"user_id": "U-CARD", "save_payment_method": "true"}}, db)
            assert db.query(SavedPaymentMethodDB).filter_by(user_id="U-CARD").count() == 1
    finally:
        stripe.PaymentIntent.retrieve = orig
    print("OK  - gravar cartão: só com opt-in, 1.º fica favorito, idempotente")


def teste_cartao_favorito_paga_com_confirmacao_dos_4_digitos():
    token = c.post("/clientes/registo", json={"id_antigo": "U-66666"}).json()["token"]
    with Sessao() as db:
        db.add(SavedPaymentMethodDB(user_id="U-66666", stripe_customer_id="cus_fav",
                                    stripe_payment_method_id="pm_fav", card_brand="visa", card_last4="4242"))
        db.commit()
        mid = db.query(SavedPaymentMethodDB).filter_by(stripe_payment_method_id="pm_fav").one().id

    assert c.put(f"/users/U-66666/saved-payment-methods/{mid}/favorite").status_code == 401
    assert c.put(f"/users/U-66666/saved-payment-methods/{mid}/favorite", headers=_bearer(token)).status_code == 200
    metodos = c.get("/users/U-66666/saved-payment-methods", headers=_bearer(token)).json()["methods"]
    assert metodos[0]["is_favorite"] is True, metodos

    chamadas = []
    orig = (stripe.PaymentMethod.attach, stripe.PaymentIntent.create)
    stripe.PaymentMethod.attach = lambda pm, **kw: chamadas.append(("attach", pm))
    stripe.PaymentIntent.create = lambda **kw: (chamadas.append(("PI", kw)), Obj(id="pi_fav", client_secret="cs"))[1]
    corpo = {"user_id": "U-66666", "user_name": "Dona", "user_address": "Rua Y", "user_phone": "9",
             "delivery_type": "pickup", "total_delivery_fee": 0, "total_service_fee": 0.6,
             "payment_method_id": "pm_fav", "card_last4_confirm": "4242",
             "sub_orders": [{"restaurant_gid": "R-A", "restaurant_name": "Pizzaria A", "restaurant_category": "Pizzaria",
                             "items": [{"product_gid": "P-A", "quantity": 1}], "delivery_fee": 0, "base_time": 15}]}
    try:
        r = c.post("/orders/initiate-checkout", json=corpo, headers=_bearer(token))
        assert r.status_code == 200 and r.json().get("auto_paid") is True, r.text
        pi = [kw for n, kw in chamadas if n == "PI"][-1]
        assert pi["off_session"] is True and pi["payment_method"] == "pm_fav", pi
        r = c.post("/orders/initiate-checkout", json={**corpo, "card_last4_confirm": "0000"}, headers=_bearer(token))
        assert r.status_code == 400, r.status_code
        r = c.post("/orders/initiate-checkout", json=corpo)
        assert r.status_code == 401, r.status_code
    finally:
        stripe.PaymentMethod.attach, stripe.PaymentIntent.create = orig
    print("OK  - cartão favorito: paga off-session com os 4 dígitos certos; 400 se errados; 401 sem token")


def teste_pedidos_e_estado_do_cliente():
    token = c.post("/clientes/registo", json={"id_antigo": "U-77777"}).json()["token"]
    with Sessao() as db:
        db.add(OrderDB(gid="mst_x", customer_name="C", delivery_address="Rua", status="Pendente",
                       total=10.0, user_id="U-77777", tracking_code="123"))
        db.commit()
        oid = db.query(OrderDB).filter_by(gid="mst_x").one().id
    outro = c.post("/clientes/registo", json={}).json()["token"]
    assert c.get("/orders/customer/U-77777", headers=_bearer(outro)).status_code == 403
    assert c.get("/orders/customer/U-77777", headers=_bearer(token)).status_code == 200
    with _Flag("CLIENTE"):
        assert c.get("/orders/customer/U-77777").status_code == 401
    r = c.put(f"/orders/{oid}/status", json={"status": "Pronto para tudo"}, headers=_bearer(token))
    assert r.status_code == 400, r.status_code
    r = c.put(f"/orders/{oid}/status", json={"status": "Entregue"}, headers=_bearer(outro))
    assert r.status_code == 403, r.status_code
    r = c.post(f"/orders/{oid}/cancel", headers=_bearer(outro))
    assert r.status_code == 403, r.status_code
    print("OK  - pedidos do cliente: outro cliente 403; estado do pedido só 'Entregue'/'Cancelado'")


def teste_upload_so_de_imagens():
    from services import s3_service
    enviados = []
    orig = s3_service.upload_file_to_s3
    upload_routes.upload_file_to_s3 = lambda f, nome, folder: (enviados.append(nome), f"https://b/{folder}/{nome}.webp")[1]
    try:
        r = c.post("/upload/image", files={"file": ("x.svg", b"<svg onload='alert(1)'/>", "image/svg+xml")})
        assert r.status_code == 400 and not enviados, (r.status_code, enviados)
        png = io.BytesIO()
        Image.new("RGB", (4, 4)).save(png, format="PNG")
        r = c.post("/upload/image", files={"file": ("a.png", png.getvalue(), "image/png")})
        assert r.status_code == 200 and enviados == ["a.png"], r.text
        with _Flag("RESTAURANTE"):
            assert c.post("/upload/image", files={"file": ("a.png", png.getvalue(), "image/png")}).status_code == 401
            token_a = _login_restaurante("a", "senha-nova")
            r = c.post("/upload/image", headers=_bearer(token_a), files={"file": ("a.png", png.getvalue(), "image/png")})
            assert r.status_code == 200, r.text
    finally:
        upload_routes.upload_file_to_s3 = orig
    print("OK  - upload: SVG/não-imagem recusado (400); com a flag, só restaurante com sessão")


if __name__ == "__main__":
    teste_token_assinado_tipo_e_prazo()
    teste_painel_stripe_so_para_o_dono()
    teste_mudar_senha_invalida_token()
    teste_cardapio_e_pedidos_do_restaurante()
    teste_estafeta_so_com_o_seu_token()
    teste_registo_do_cliente_e_id_antigo()
    teste_cartoes_guardados_so_com_o_token()
    teste_reclamar_id_antigo_nao_herda_cartoes()
    teste_guardar_cartao_do_pagamento()
    teste_cartao_favorito_paga_com_confirmacao_dos_4_digitos()
    teste_pedidos_e_estado_do_cliente()
    teste_upload_so_de_imagens()
    print("\nTodos os testes de acesso passaram.")
