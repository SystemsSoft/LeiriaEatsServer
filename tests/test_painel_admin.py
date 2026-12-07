"""
Painel do CTO (/admin): TOTP, login com 2FA, bloqueio, auditoria, números do resumo e gravação
da telemetria da IA na base.

Execução:
    python3 tests/test_painel_admin.py
"""
import os
import sys
import warnings
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
warnings.filterwarnings("ignore")
os.environ["AUTH_SECRET"] = "segredo-de-teste-painel"
os.environ.setdefault("GEMINI_API_KEY", "test-key-nao-usada")
os.environ["TELEMETRIA_NA_BASE"] = "true"

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core import acesso, senhas, totp
from core.database import Base, get_db
from core.sql_models import (
    AdminAuditoriaDB, AdminDB, DeliveryRouteDB, DriverDB, OrderDB, RouteStopDB, SubOrderDB, TelemetriaTurnoDB,
)
from api.routes import admin_routes
from services import painel_admin, telemetry

motor = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
Base.metadata.create_all(bind=motor)
Sessao = sessionmaker(bind=motor)

app = FastAPI()
app.include_router(admin_routes.router)


def _db():
    db = Sessao()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = _db
cliente = TestClient(app)
SEGREDO = totp.gerar_segredo()


def _criar_admin(login="cto", senha="senha-muito-longa"):
    db = Sessao()
    db.query(AdminDB).filter(AdminDB.login == login).delete()
    db.add(AdminDB(login=login, password=senhas.gerar_hash(senha), totp_secret=SEGREDO, totp_ultimo_passo=0, ativo=True))
    db.commit()
    db.close()


def _entrar(login="cto", senha="senha-muito-longa", codigo=None):
    return cliente.post("/admin/api/login", json={"login": login, "senha": senha,
                                                  "codigo": codigo or totp.codigo_atual(SEGREDO)})


# ── TOTP ─────────────────────────────────────────────────────────────────────

def teste_totp_vetor_rfc6238():
    # RFC 6238, anexo B: segredo ASCII "12345678901234567890", T=59 -> 94287082 (8 dígitos) -> 287082
    segredo = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert totp.codigo_atual(segredo, agora=59) == "287082"
    assert totp.verificar(segredo, "287082", agora=59) == 1
    assert totp.verificar(segredo, "287082", ultimo_passo_usado=1, agora=59) is None  # sem reutilizar
    assert totp.verificar(segredo, "000000", agora=59) is None
    assert totp.verificar(segredo, "abc", agora=59) is None
    print("OK  - TOTP segue a RFC 6238 e não aceita o mesmo código duas vezes")


# ── Login e sessão ──────────────────────────────────────────────────────────

def teste_rotas_fechadas_sem_token_e_com_token_de_outro_tipo():
    assert cliente.get("/admin/api/resumo").status_code == 401
    t_rest = acesso.emitir(acesso.RESTAURANTE, "cto")
    assert cliente.get("/admin/api/resumo", headers={"Authorization": f"Bearer {t_rest}"}).status_code == 401
    print("OK  - sem token de admin, /admin/api/* responde 401 (token de restaurante não serve)")


def teste_login_com_2fa_e_reutilizacao_do_codigo():
    _criar_admin()
    codigo = totp.codigo_atual(SEGREDO)
    r = _entrar(codigo=codigo)
    assert r.status_code == 200, r.text
    tk = r.json()["token"]
    assert cliente.get("/admin/api/eu", headers={"Authorization": f"Bearer {tk}"}).json() == {"login": "cto"}
    # o mesmo código não volta a entrar
    assert _entrar(codigo=codigo).status_code == 401
    # token de admin não abre rotas de restaurante
    try:
        acesso.exigir_restaurante(type("R", (), {"gid": "cto", "password": ""})(), f"Bearer {tk}", "teste")
        assert False, "devia recusar"
    except Exception as e:
        assert getattr(e, "status_code", None) == 403
    print("OK  - login com senha + código; código usado não repete; token admin não serve a restaurante")


def teste_senha_errada_e_bloqueio_apos_5_falhas():
    _criar_admin()
    for _ in range(admin_routes.MAX_FALHAS):
        assert _entrar(senha="errada").status_code == 401
    assert _entrar().status_code == 429  # bloqueada, mesmo com senha e código certos
    db = Sessao()
    acoes = [a.acao for a in db.query(AdminAuditoriaDB).all()]
    db.close()
    assert "login_falhou" in acoes and "login_bloqueado" in acoes
    print("OK  - 5 falhas bloqueiam a conta e tudo fica no registo de auditoria")


def teste_conta_inexistente_responde_igual():
    r = _entrar(login="ninguem")
    assert r.status_code == 401 and r.json()["detail"] == "Login, senha ou código errados."
    print("OK  - conta inexistente dá a mesma resposta que senha errada")


def teste_mudar_2fa_invalida_sessoes():
    _criar_admin(login="cto2")
    tk = _entrar(login="cto2").json()["token"]
    db = Sessao()
    a = db.query(AdminDB).filter(AdminDB.login == "cto2").first()
    a.totp_secret = totp.gerar_segredo()
    db.commit()
    db.close()
    assert cliente.get("/admin/api/eu", headers={"Authorization": f"Bearer {tk}"}).status_code == 401
    print("OK  - repor o 2FA termina as sessões abertas")


# ── Números do resumo ───────────────────────────────────────────────────────

def _semear():
    db = Sessao()
    agora = datetime.now(timezone.utc)
    # 1) autorização presa
    db.add(OrderDB(gid="o-presa", status="Pendente", total=20, payment_flow="MANUAL_CAPTURE",
                   payment_status="AUTHORIZED", authorized_amount=20, created_at=agora - timedelta(hours=2),
                   authorization_expires_at=agora - timedelta(minutes=5)))
    # 2) pagamento esquecido (PENDING_PAYMENT há 3 h)
    db.add(OrderDB(gid="o-esq", status="PENDING_PAYMENT", total=10, payment_intent_id="pi_x",
                   payment_flow="MANUAL_CAPTURE", payment_status="REQUIRES_PAYMENT", created_at=agora - timedelta(hours=3)))
    # 3) pago, aceite, sem repasse ao restaurante; entregue por rota sem pagar ao estafeta
    db.add(OrderDB(gid="o-pago", status="Entregue", total=30, captured_amount=30, payment_intent_id="pi_y",
                   payment_flow="MANUAL_CAPTURE", payment_status="CAPTURED", total_service_fee=1.5,
                   total_delivery_fee=3, created_at=agora - timedelta(hours=1)))
    db.add(SubOrderDB(gid="s-pago", master_order_gid="o-pago", restaurant_gid="r-tasca", restaurant_name="Tasca", status="Entregue",
                      total=27, accepted_at=agora - timedelta(minutes=50)))
    # 4) sub-pedido expirado sem resposta
    db.add(OrderDB(gid="o-exp", status="Cancelado", total=12, payment_flow="MANUAL_CAPTURE",
                   payment_status="CANCELED", created_at=agora - timedelta(hours=1)))
    db.add(SubOrderDB(gid="s-exp", master_order_gid="o-exp", restaurant_gid="r-lenta", restaurant_name="Lenta", status="Cancelado", total=12,
                      declined_at=agora, decline_reason="Sem resposta do restaurante em 15 minutos (recusa automática)"))
    db.add(DriverDB(gid="d1", login="d1", password="x", name="Rui", stripe_account_id=None))
    db.add(DeliveryRouteDB(gid="r1", master_order_gid="o-pago", driver_gid="d1", status="COMPLETED",
                           estimated_fee=3, completed_at=agora - timedelta(minutes=10)))
    db.add(RouteStopDB(route_gid="r1", sub_order_gid="s-pago", sequence=1))
    db.commit()
    db.close()


def teste_resumo_encontra_os_problemas_de_dinheiro_e_funil():
    _semear()
    db = Sessao()
    r = painel_admin.resumo(db, dias=7)
    db.close()
    d, f = r["dinheiro"], r["funil"]
    assert [p["gid"] for p in d["autorizacoes_presas"]] == ["o-presa"]
    assert [p["gid"] for p in d["pagamentos_esquecidos"]] == ["o-esq"]
    assert [x["sub_gid"] for x in d["repasses_restaurantes_pendentes"]] == ["s-pago"]
    assert d["repasses_estafetas_pendentes"][0]["motivo_provavel"] == "estafeta sem conta Stripe apta"
    assert d["volume_pago"] == 30 and d["taxas_servico"] == 1.5
    assert f["etapas"][0]["valor"] == 4 and f["sub_pedidos"]["expirados_sem_resposta"] == 1
    lenta = next(l for l in f["por_restaurante"] if l["gid"] == "r-lenta")
    assert lenta == {**lenta, "recebidos": 1, "aceites": 0, "expirados": 1, "taxa_expiracao": 1.0, "vendas": 0}
    tasca = next(l for l in f["por_restaurante"] if l["gid"] == "r-tasca")
    assert tasca["aceites"] == 1 and tasca["entregues"] == 1 and tasca["vendas"] == 27
    assert f["minutos_ate_aceite"]["p50"] is not None and f["minutos_ate_entrega"]["p50"] is not None
    print("OK  - resumo mostra autorização presa, pagamento esquecido, repasses por fazer e expirados")


def teste_funil_de_um_so_restaurante():
    db = Sessao()
    desde, agora = painel_admin.periodo(7)
    f = painel_admin.funil(db, desde, agora, restaurante_gid="r-tasca")
    db.close()
    assert f["restaurante"]["gid"] == "r-tasca" and f["restaurante"]["nome"] == "Tasca"
    assert [e["valor"] for e in f["etapas"]] == [1, 1, 1, 1, 1]  # recebido, pago, aceite, saiu, entregue
    assert f["sub_pedidos"]["expirados_sem_resposta"] == 0 and f["vendas"] == 27
    assert f["rotas"]["total"] == 1 and f["minutos_ate_entrega"]["p50"] is not None
    assert {l["gid"] for l in f["por_restaurante"]} >= {"r-tasca", "r-lenta"}  # a lista para escolher é de todos
    print("OK  - funil filtrado conta só os sub-pedidos do restaurante escolhido")


# ── Telemetria gravada na base ──────────────────────────────────────────────

def teste_telemetria_vai_para_a_base_e_aparece_no_resumo():
    telemetry._garantir_thread = lambda: None  # o teste grava à mão, sem a thread
    for i in range(4):
        telemetry.registrar_turno(
            session_id=f"sess{i}", restaurant_gid=None, modelo="gemini-x", ms_e5=10, ms_pool=5, ms_ttft=300 + i,
            ms_total=1000 + i * 100, pool_size=8, tokens_prompt_estimado=900, tags_emitidas=1,
            tags_aplicadas=0 if i == 0 else 1, promessa_de_acao=True, divergencia_de_preco=(i == 1),
            motivo_fallback="timeout" if i == 2 else None)
    assert telemetry.gravar_pendentes(Sessao) == 4
    db = Sessao()
    assert db.query(TelemetriaTurnoDB).count() == 4
    ia = painel_admin.resumo(db, dias=1)["ia"]
    db.close()
    assert ia["turnos"] == 4
    assert ia["promessa_sem_execucao"] == {"quantidade": 1, "taxa": 0.25}
    assert ia["divergencia_de_preco"]["quantidade"] == 1 and ia["fallback"]["motivos"] == {"timeout": 1}
    assert ia["ms_total"]["p50"] == 1150.0
    print("OK  - turnos da IA gravados na base e agregados no painel")


def teste_rota_resumo_com_sessao():
    _criar_admin(login="cto3")
    tk = _entrar(login="cto3").json()["token"]
    r = cliente.get("/admin/api/resumo?dias=30", headers={"Authorization": f"Bearer {tk}"})
    assert r.status_code == 200 and set(r.json()) >= {"dinheiro", "funil", "ia"}
    f = cliente.get("/admin/api/funil?dias=30&restaurante=r-lenta", headers={"Authorization": f"Bearer {tk}"})
    assert f.status_code == 200 and f.json()["sub_pedidos"]["expirados_sem_resposta"] == 1
    assert cliente.get("/admin/api/funil?restaurante=r-lenta").status_code == 401
    a = cliente.get("/admin/api/auditoria", headers={"Authorization": f"Bearer {tk}"}).json()["eventos"]
    assert a and a[0]["acao"] == "login_ok"
    print("OK  - /admin/api/resumo e /auditoria respondem com sessão válida")


if __name__ == "__main__":
    teste_totp_vetor_rfc6238()
    teste_rotas_fechadas_sem_token_e_com_token_de_outro_tipo()
    teste_login_com_2fa_e_reutilizacao_do_codigo()
    teste_senha_errada_e_bloqueio_apos_5_falhas()
    teste_conta_inexistente_responde_igual()
    teste_mudar_2fa_invalida_sessoes()
    teste_resumo_encontra_os_problemas_de_dinheiro_e_funil()
    teste_funil_de_um_so_restaurante()
    teste_telemetria_vai_para_a_base_e_aparece_no_resumo()
    teste_rota_resumo_com_sessao()
    print("\nTodos os testes do painel passaram.")
