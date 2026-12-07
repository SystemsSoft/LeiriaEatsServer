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
    AdminAuditoriaDB, AdminDB, DeliveryRouteDB, DriverDB, IaUsoDB, OrderDB, RouteStopDB, SubOrderDB, TelemetriaTurnoDB,
)
from api.routes import admin_routes
from services import custo_ia, painel_admin, telemetry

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


def teste_resumo_filtrado_por_restaurante_em_todas_as_seccoes():
    db = Sessao()
    r = painel_admin.resumo(db, dias=7, restaurante_gid="r-tasca")
    vazio = painel_admin.resumo(db, dias=7, restaurante_gid="r-lenta")
    db.close()
    d = r["dinheiro"]
    # Tasca: o pedido pago conta com o valor do sub-pedido dela (27), não o total do pedido (30)
    assert d["volume_pago"] == 27 and d["pedidos_pagos"] == 1 and d["taxas_servico"] is None
    assert [x["sub_gid"] for x in d["repasses_restaurantes_pendentes"]] == ["s-pago"]
    assert len(d["repasses_estafetas_pendentes"]) == 1  # a rota r1 passa pela Tasca
    assert d["autorizacoes_presas"] == [] and d["pagamentos_esquecidos"] == []  # pedidos sem a Tasca
    assert r["restaurante"]["gid"] == "r-tasca" and r["funil"]["restaurante"]["gid"] == "r-tasca"
    vd = vazio["dinheiro"]
    assert vd["volume_pago"] == 0 and vd["repasses_restaurantes_pendentes"] == [] and vd["repasses_estafetas_pendentes"] == []
    print("OK  - filtro por restaurante aplica-se a dinheiro, pedidos e IA")


# ── Restaurantes ────────────────────────────────────────────────────────────

def _semear_restaurantes():
    from core.sql_models import ProductDB, RestaurantDB, RestaurantHourDB
    db = Sessao()
    db.add(RestaurantDB(gid="r-tasca", name="Tasca", login="tasca", password=senhas.gerar_hash("tasca-senha"),
                        status="ACTIVE", stripe_account_id="acct_1", stripe_onboarding_completed=True,
                        latitude=39.7, longitude=-8.8, phone="244", image_url="x.jpg"))
    # restaurante antigo: senha em texto simples, sem Stripe, sem coordenadas nem horário
    db.add(RestaurantDB(gid="r-lenta", name="Lenta", login="lenta", password="segredo123", status="ACTIVE"))
    db.commit()
    tasca = db.query(RestaurantDB).filter(RestaurantDB.gid == "r-tasca").first()
    for dia in range(7):
        db.add(RestaurantHourDB(restaurant_id=tasca.id, day_of_week=dia, open_time="00:00", close_time="23:59"))
    db.add(ProductDB(name="Bitoque", price=9.5, image_url="b.jpg", restaurant_id=tasca.id, is_available=True,
                     transit_tolerance_minutes=20))
    db.commit()
    db.close()


def teste_validacoes_dos_restaurantes():
    from services import restaurantes_admin as ra
    assert ra.formato_senha(senhas.gerar_hash("x")) == "seguro"
    assert ra.formato_senha("a" * 64) == "sem_salt" and ra.formato_senha("abc") == "texto_simples"
    assert ra.formato_senha("") == "vazia"
    _semear_restaurantes()
    db = Sessao()
    lista = {l["gid"]: l for l in ra.listar(db)}
    db.close()
    lenta, tasca = lista["r-lenta"], lista["r-tasca"]
    criticos = {v["chave"] for v in lenta["validacoes"] if v["nivel"] == "critico"}
    assert {"senha", "stripe", "estado", "localizacao", "horario", "produtos"} <= criticos
    assert lenta["senha"] == "texto_simples" and "password" not in lenta
    assert tasca["problemas"]["critico"] == 0 and tasca["aberto_agora"] is True
    assert list(lista)[0] == "r-lenta"  # os piores primeiro
    print("OK  - validações apanham senha em texto simples, Stripe, estado, localização, horário e cardápio")


def teste_acoes_nos_restaurantes_ficam_na_auditoria():
    _criar_admin(login="cto4")
    cab = {"Authorization": f"Bearer {_entrar(login='cto4').json()['token']}"}
    assert cliente.get("/admin/api/restaurantes").status_code == 401
    assert cliente.get("/admin/api/restaurantes", headers=cab).status_code == 200
    det = cliente.get("/admin/api/restaurantes/r-tasca", headers=cab).json()
    assert len(det["horario"]) == 7 and "password" not in det
    # ativar sem Stripe é recusado; inativar é aceite
    r = cliente.post("/admin/api/restaurantes/r-lenta/estado", json={"estado": "ACTIVE"}, headers=cab)
    assert r.status_code == 409
    r = cliente.post("/admin/api/restaurantes/r-lenta/estado", json={"estado": "INACTIVE"}, headers=cab)
    assert r.status_code == 200 and r.json()["estado"] == "INACTIVE"
    assert cliente.post("/admin/api/restaurantes/r-lenta/estado", json={"estado": "X"}, headers=cab).status_code == 409
    # redefinir senha: devolve a nova uma vez, guarda com hash, termina o token antigo do restaurante
    db = Sessao()
    from core.sql_models import RestaurantDB
    antes = db.query(RestaurantDB).filter(RestaurantDB.gid == "r-lenta").first()
    token_antigo = acesso.emitir(acesso.RESTAURANTE, "r-lenta", acesso.versao_da_senha(antes.password))
    db.close()
    nova = cliente.post("/admin/api/restaurantes/r-lenta/redefinir-senha", headers=cab).json()["senha_temporaria"]
    db = Sessao()
    depois = db.query(RestaurantDB).filter(RestaurantDB.gid == "r-lenta").first()
    assert senhas.verificar(nova, depois.password) and depois.password.startswith("pbkdf2_sha256$")
    try:
        acesso.exigir_restaurante(depois, f"Bearer {token_antigo}", "teste")
        assert False, "token antigo devia deixar de valer"
    except Exception as e:
        assert getattr(e, "status_code", None) == 401
    acoes = [(a.acao, a.alvo, a.detalhe) for a in db.query(AdminAuditoriaDB).filter(AdminAuditoriaDB.admin_login == "cto4").all()]
    db.close()
    assert ("restaurante_estado", "r-lenta", '{"de": "ACTIVE", "para": "INACTIVE"}') in acoes
    assert any(a == "restaurante_senha_redefinida" and alvo == "r-lenta" and not det_ for a, alvo, det_ in acoes)
    assert all(nova not in (d or "") for _, _, d in acoes)  # a senha nunca vai para o registo
    assert cliente.get("/admin/api/restaurantes/nao-existe", headers=cab).status_code == 404
    print("OK  - estado e senha mudados pelo painel, com regras, auditoria e sessões terminadas")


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


def teste_custo_da_ia_por_canal():
    from types import SimpleNamespace as N
    telemetry._garantir_thread = lambda: None
    db = Sessao()
    db.query(IaUsoDB).delete()
    db.commit()
    texto, audio = N(modality="TEXT"), N(modality="AUDIO")
    # Texto: alias "-latest" com model_version real; 1000 de entrada + 200 de saída + 100 de raciocínio.
    custo_ia.registar_resposta(custo_ia.TEXTO, "gemini-flash-lite-latest", N(
        model_version="gemini-3.5-flash-lite-001",
        usage_metadata=N(prompt_token_count=1000, candidates_token_count=200, thoughts_token_count=100)))
    # Voz (TTS): saída em áudio.
    custo_ia.registar_resposta(custo_ia.VOZ, "models/gemini-3.1-flash-tts-preview", N(
        model_version=None, usage_metadata=N(prompt_token_count=50, candidates_token_count=1000)),
        saida_padrao="audio")
    # Tempo real, ligação A: contagens por turno (não crescem sempre) -> somam-se.
    for e, s_ in [(100, 50), (40, 20), (90, 10)]:
        custo_ia.registar(custo_ia.TEMPO_REAL, "models/gemini-3.1-flash-live-preview", N(
            prompt_token_count=e, prompt_tokens_details=[N(modality="AUDIO", token_count=e)],
            response_token_count=s_, response_tokens_details=[N(modality="AUDIO", token_count=s_)]),
            sessao="A", saida_padrao="audio")
    # Ligação B: contagens que só crescem -> acumulado da ligação, conta só a última.
    for e in (100, 200, 300):
        custo_ia.registar(custo_ia.TEMPO_REAL, "models/gemini-3.1-flash-live-preview",
                          N(prompt_token_count=e, response_token_count=e), sessao="B", saida_padrao="audio")
    custo_ia.registar(custo_ia.TEXTO, "modelo-desconhecido", N(prompt_token_count=10, candidates_token_count=1))
    custo_ia.registar_embeddings("gemini-embedding-001", ["x" * 4000])
    assert telemetry.gravar_pendentes(Sessao) == 10
    c = painel_admin.resumo(db, dias=1)["ia"]["custo"]
    db.close()
    t = c["total"]
    assert t["por_canal"]["texto"]["custo_usd"] == round((1000 * 0.30 + 300 * 2.50) / 1e6, 4)
    assert t["por_canal"]["voz"]["custo_usd"] == round((50 * 1.00 + 1000 * 20.00) / 1e6, 4)
    live = (230 * 3.00 + 80 * 12.00) / 1e6 + (300 * 0.75 + 300 * 12.00) / 1e6  # B sem detalhe: entrada texto
    assert t["por_canal"]["tempo_real"]["custo_usd"] == round(live, 4)
    assert t["por_canal"]["tempo_real"]["chamadas"] == 4 and t["ligacoes_tempo_real"] == 2
    assert t["por_canal"]["pesquisa"]["custo_usd"] == round(1000 * 0.15 / 1e6, 4)
    assert t["modelos_sem_preco"] == ["modelo-desconhecido"]
    assert c["periodo"]["total_usd"] == t["total_usd"] and c["medido_desde"]
    assert sum(d["valor"] for d in c["periodo"]["por_dia"]) > 0
    # Preço por data: a mudança de 2027 entra sozinha.
    from datetime import date
    assert custo_ia.preco("gemini-3.8-flash", date(2027, 1, 1))["saida_texto"] == 7.50
    assert custo_ia.preco("gemini-3.8-flash", date(2026, 12, 31))["saida_texto"] == 3.75
    print("OK  - custo da IA por canal (texto, voz, tempo real, pesquisa)")


def teste_rota_resumo_com_sessao():
    _criar_admin(login="cto3")
    tk = _entrar(login="cto3").json()["token"]
    r = cliente.get("/admin/api/resumo?dias=30", headers={"Authorization": f"Bearer {tk}"})
    assert r.status_code == 200 and set(r.json()) >= {"dinheiro", "funil", "ia"}
    f = cliente.get("/admin/api/resumo?dias=30&restaurante=r-lenta", headers={"Authorization": f"Bearer {tk}"})
    assert f.status_code == 200 and f.json()["funil"]["sub_pedidos"]["expirados_sem_resposta"] == 1
    assert cliente.get("/admin/api/resumo?restaurante=r-lenta").status_code == 401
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
    teste_resumo_filtrado_por_restaurante_em_todas_as_seccoes()
    teste_validacoes_dos_restaurantes()
    teste_acoes_nos_restaurantes_ficam_na_auditoria()
    teste_telemetria_vai_para_a_base_e_aparece_no_resumo()
    teste_custo_da_ia_por_canal()
    teste_rota_resumo_com_sessao()
    print("\nTodos os testes do painel passaram.")
