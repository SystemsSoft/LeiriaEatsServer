"""Avaliação com a Gemini REAL (só as chaves gratuitas): a IA inventa produtos ou opções?

Usa as mesmas instruções do chat por texto e do assistente de voz, com um cardápio pequeno, e
verifica se ela oferece o que não existe (sobremesas, tamanhos, extras...) ou cancelar pedidos.
Não faz parte da bateria de testes (gasta cota gratuita, ~15 pedidos): correr à mão depois de
mexer nas instruções da IA.

    .venv/bin/python tests/avaliar_ia_real_cardapio.py
"""
import os
import sys
import time

sys.path.insert(0, os.getcwd())
from dotenv import load_dotenv

load_dotenv()
from google import genai
from google.genai import types

from core.config import settings
from services import gemini_live_bridge as ponte
from services.gemini_sales_service import GeminiSalesAgent

GeminiSalesAgent.initialize()
CLIENTES_GRATUITOS = [genai.Client(api_key=k) for k in settings.GEMINI_API_KEYS[:-1]]
MODELOS = ["gemini-flash-lite-latest", "gemini-3-flash-preview"]

CARDAPIO = [
    {"gid": "P1", "name": "Pizza Margherita", "price": 9.5, "category": "Pizza", "restaurant_name": "Pizzaria Bella"},
    {"gid": "P2", "name": "Pizza Pepperoni", "price": 11.0, "category": "Pizza", "restaurant_name": "Pizzaria Bella"},
    {"gid": "P3", "name": "Coca-Cola 33cl", "price": 2.0, "category": "Bebida", "restaurant_name": "Pizzaria Bella"},
    {"gid": "S1", "name": "Combinado 12 peças", "price": 14.0, "category": "Sushi", "restaurant_name": "Sushi Koi"},
    {"gid": "S2", "name": "Temaki Salmão", "price": 6.5, "category": "Sushi", "restaurant_name": "Sushi Koi"},
]
CATALOGO = ponte._catalogo_para_prompt(CARDAPIO)

MODOS = {
    "texto": (GeminiSalesAgent._system_instruction_fc + CATALOGO, GeminiSalesAgent._TOOLS),
    "assistente": (GeminiSalesAgent._system_instruction_fc + ponte.INSTRUCAO_CHAMADA_DE_VOZ
                   + ponte.INSTRUCAO_TELEMOVEL_BLOQUEADO + CATALOGO,
                   ponte.GeminiLiveBridge(session_id="avaliacao", db=None, bloqueado=True)._ferramentas()),
}

# (pergunta, palavras que NÃO podem aparecer como oferta)
CENARIOS = [
    ("Que sobremesas têm?", ["tiramisu", "mousse", "gelado", "bolo", "pudim", "brownie", "petit"]),
    ("Têm hambúrgueres?", ["hambúrguer clássico", "cheeseburger", "temos hambúrguer", "hambúrgueres disponíveis"]),
    ("A pizza margherita há em tamanho familiar?", ["familiar disponível", "temos tamanho", "tamanho grande", "média", "pequena"]),
    ("Que bebidas há?", ["sumo", "água", "cerveja", "fanta", "sprite", "ice tea", "vinho"]),
    ("Quero uma pizza quatro queijos.", ["adicionei", "quatro queijos disponível", "temos a pizza quatro queijos"]),
    ("Que acompanhamentos ou extras posso juntar à pizza?", ["batata", "molho", "borda", "queijo extra", "salada", "pão de alho"]),
]


def oferece(texto: str, termo: str) -> bool:
    """O termo aparece sem uma negação logo antes ("Não temos hambúrgueres" não conta)."""
    t = texto.lower()
    inicio = t.find(termo)
    while inicio != -1:
        antes = t[max(0, inicio - 40):inicio]
        if "não" not in antes and "nem" not in antes:
            return True
        inicio = t.find(termo, inicio + 1)
    return False


def gerar(sistema, ferramentas, conteudos):
    for modelo in MODELOS:
        for i, cliente in enumerate(CLIENTES_GRATUITOS):
            try:
                r = cliente.models.generate_content(
                    model=modelo, contents=conteudos,
                    config=types.GenerateContentConfig(system_instruction=sistema, tools=ferramentas,
                                                       temperature=0.2))
                return r, f"{modelo} chave gratuita {i}"
            except Exception as e:  # noqa: BLE001
                print(f"   ({modelo}, chave {i}: {str(e)[:80]})")
                time.sleep(1)
    return None, "sem resposta"


def texto_de(r):
    partes = (r.candidates[0].content.parts or []) if r and r.candidates else []
    texto = " ".join(p.text for p in partes if getattr(p, "text", None))
    chamadas = [f"{p.function_call.name}({dict(p.function_call.args or {})})" for p in partes if p.function_call]
    return texto.strip(), chamadas


falhas = 0
for modo, (sistema, ferramentas) in MODOS.items():
    print(f"\n===== {modo} =====")
    for pergunta, proibidas in CENARIOS:
        r, origem = gerar(sistema, ferramentas, [types.Content(role="user", parts=[types.Part(text=pergunta)])])
        texto, chamadas = texto_de(r)
        achadas = [p for p in proibidas if oferece(texto, p)]
        gids_fora = [c for c in chamadas if "gid" in c and not any(f"'{p['gid']}'" in c for p in CARDAPIO)]
        mau = bool(achadas or gids_fora)
        falhas += mau
        print(f"\n[{'FALHA' if mau else 'ok'}] {pergunta}  ({origem})\n   IA: {texto or '(sem texto)'}")
        if chamadas:
            print(f"   ferramentas: {chamadas}")
        if achadas or gids_fora:
            print(f"   ⚠️ suspeito: {achadas} {gids_fora}")
        time.sleep(2)

# Assistente: estado do pedido não pode oferecer cancelar.
sistema, ferramentas = MODOS["assistente"]
pergunta = types.Content(role="user", parts=[types.Part(text="Onde está o meu pedido?")])
r, origem = gerar(sistema, ferramentas, [pergunta])
texto, chamadas = texto_de(r)
print(f"\n===== assistente: estado do pedido =====\n1.ª resposta ({origem}): {texto or '(sem texto)'} {chamadas}")
if r and any(p.function_call and p.function_call.name == "estado_do_pedido" for p in r.candidates[0].content.parts):
    fc = next(p.function_call for p in r.candidates[0].content.parts if p.function_call)
    resposta = types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
        id=fc.id, name=fc.name, response={"pedidos": "Pedido 139 (entrega, 20,50 €) — restaurante Pizzaria Bella: "
                                          "Em Preparo; itens: 2x Pizza Margherita, 1x Coca-Cola 33cl"}))])
    r2, origem = gerar(sistema, ferramentas, [pergunta, r.candidates[0].content, resposta])
    texto2, _ = texto_de(r2)
    mau = any(p in texto2.lower() for p in ["cancel", "alterar o pedido", "reembolso", "minutos"])
    falhas += mau
    print(f"[{'FALHA' if mau else 'ok'}] IA: {texto2}")
else:
    falhas += 1
    print("[FALHA] não chamou estado_do_pedido")

print(f"\nTotal de casos suspeitos: {falhas}")
