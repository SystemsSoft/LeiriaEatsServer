"""
A IA (chat por texto, ligação de voz e assistente "Olá Koma") só oferece produtos que o cliente
encontra e pode pedir na app: nada esgotado nem de restaurante que a app não mostra (status ACTIVE,
como em catalogo_routes.py).

Execução:
    python3 tests/test_cardapio_ia.py
"""
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("GEMINI_API_KEY", "test-key-nao-usada")
os.environ.setdefault("USE_REDIS", "false")

import torch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.database import Base
from core.sql_models import ProductDB, RestaurantDB
from services import gemini_live_bridge as ponte
from services.ai_service import AIService
from services.gemini_sales_service import GeminiSalesAgent
from services.hybrid_ai_service import HybridAIService
from services.session_service import CartItem, UserSession


class _ModeloFake:
    def encode(self, textos, convert_to_tensor=True):
        n = len(textos) if isinstance(textos, list) else 1
        return torch.zeros((n, 4))


def _carregar_catalogo():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    stripe_ok = {"stripe_account_id": "acct_x", "stripe_onboarding_completed": True}
    ativo = RestaurantDB(name="Ativo", category="X", login="a", password="x", gid="R_ATIVO",
                         status="ACTIVE", **stripe_ok)
    inativo = RestaurantDB(name="Inativo", category="X", login="i", password="x", gid="R_INATIVO",
                           status="INACTIVE", **stripe_ok)
    pendente = RestaurantDB(name="Pendente", category="X", login="p", password="x", gid="R_PENDENTE",
                            status="PENDING", **stripe_ok)
    db.add_all([ativo, inativo, pendente])
    db.commit()
    db.add_all([
        ProductDB(gid="P_OK", name="Pizza", description="", price=10, category="X",
                  restaurant_id=ativo.id, is_available=True),
        ProductDB(gid="P_ESGOTADO", name="Lasanha", description="", price=10, category="X",
                  restaurant_id=ativo.id, is_available=False),
        ProductDB(gid="P_INATIVO", name="Sushi", description="", price=10, category="X",
                  restaurant_id=inativo.id, is_available=True),
        ProductDB(gid="P_PENDENTE", name="Bolo", description="", price=10, category="X",
                  restaurant_id=pendente.id, is_available=True),
    ])
    db.commit()
    AIService.get_model = classmethod(lambda cls: _ModeloFake())
    AIService.reload_data(db)
    return db


def _gids(pool):
    return sorted(p.gid if hasattr(p, "gid") else p["gid"] for p in pool)


def teste_so_restaurantes_ativos_contam_como_visiveis():
    _carregar_catalogo()
    assert AIService._restaurantes_visiveis == {"R_ATIVO"}, AIService._restaurantes_visiveis
    print("OK  - só restaurantes ACTIVE (os que a app mostra) contam como cardápio")


def teste_chat_por_texto_nao_oferece_esgotados_nem_restaurantes_escondidos():
    _carregar_catalogo()
    sessao = UserSession(session_id="t")
    pool = HybridAIService._filtrar_pool_pelo_cardapio(list(AIService._product_obj_cache), sessao)
    assert _gids(pool) == ["P_OK"], _gids(pool)
    print("OK  - texto: esgotados e restaurantes fora da app saem do pool")


def teste_item_no_carrinho_fica_para_poder_ser_removido():
    _carregar_catalogo()
    sessao = UserSession(session_id="t")
    esgotado = next(p for p in AIService._product_obj_cache if p.gid == "P_ESGOTADO")
    sessao.cart.append(CartItem(product_id=esgotado.id, name="Lasanha", price=10, restaurant_gid="R_ATIVO"))
    pool = HybridAIService._filtrar_pool_pelo_cardapio(list(AIService._product_obj_cache), sessao)
    assert _gids(pool) == ["P_ESGOTADO", "P_OK"], _gids(pool)
    print("OK  - um item que já está no carrinho continua visível (para o cliente o remover)")


def teste_voz_e_assistente_usam_o_mesmo_cardapio():
    _carregar_catalogo()
    bridge = ponte.GeminiLiveBridge(session_id=f"t-{uuid.uuid4().hex[:8]}", db=None, bloqueado=True)
    pool = bridge._montar_pool_produtos()
    assert _gids(pool) == ["P_OK"], _gids(pool)
    catalogo = ponte._catalogo_para_prompt(pool)
    assert "Pizza" in catalogo and "Lasanha" not in catalogo and "Sushi" not in catalogo
    print("OK  - voz e assistente: o catálogo da chamada só tem o cardápio da app")


def teste_instrucoes_proibem_inventar_produtos():
    GeminiSalesAgent.initialize()
    for instrucao in (GeminiSalesAgent._system_instruction, GeminiSalesAgent._system_instruction_fc):
        assert "Se não está\n     na lista, para si não existe." in instrucao
    print("OK  - instruções de texto e voz proíbem citar produtos fora da lista")


if __name__ == "__main__":
    teste_so_restaurantes_ativos_contam_como_visiveis()
    teste_chat_por_texto_nao_oferece_esgotados_nem_restaurantes_escondidos()
    teste_item_no_carrinho_fica_para_poder_ser_removido()
    teste_voz_e_assistente_usam_o_mesmo_cardapio()
    teste_instrucoes_proibem_inventar_produtos()
    print("\nTodos os testes do cardápio da IA passaram.")
