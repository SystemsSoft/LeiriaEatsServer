# Arquivo: services/custo_ia.py
"""Custo do Gemini por canal: texto (chat), voz (TTS das respostas), tempo real (ligação Live) e
pesquisa (embeddings).

Cada chamada devolve `usage_metadata` com os tokens por modalidade (texto/áudio). Aqui convertemos
isso em dólares com a tabela de preços abaixo e gravamos uma linha em `ia_uso` pela mesma fila em
lote da telemetria (services/telemetry.py) — nunca atrasa nem derruba a chamada.

Preços: Gemini API, nível pago "Standard", USD por 1M de tokens, lidos da página oficial de preços
a 07/12/2026. Mudam com o tempo: PRECOS_GEMINI_JSON no .env acrescenta ou substitui modelos sem
deploy, no formato {"modelo": {"entrada_texto": x, "entrada_audio": y, "saida_texto": z, "saida_audio": w}}.
O preço procura-se pelo modelo que o Google diz ter usado (`model_version`), porque os aliases
"-latest" não dizem a que modelo apontam. Modelo sem preço: grava os tokens com custo None, e o
painel mostra-o como "sem preço" em vez de inventar um valor.

Limites conhecidos (o painel diz que é uma estimativa):
- Tokens em cache contam ao preço normal de entrada (o Google cobra menos): estimativa por excesso.
- Uma resposta em streaming abandonada a meio (limite de 1º trecho) é cobrada mas não tem contagem.
- Embeddings: a API não devolve contagem; estima-se ~4 caracteres por token.
- Tempo real: a documentação não diz se o usage_metadata de cada mensagem é do turno ou acumulado da
  ligação. Gravamos cada mensagem com o id da ligação; o painel soma (custo_por_canal decide por
  ligação — ver _somar_ligacao).
"""
import json
import os
import uuid
from datetime import date, datetime, timezone
from typing import Dict, Iterable, List, Optional

from services import telemetry

TEXTO, VOZ, TEMPO_REAL, PESQUISA = "texto", "voz", "tempo_real", "pesquisa"
CANAIS = (TEXTO, VOZ, TEMPO_REAL, PESQUISA)

# (válido a partir de, preços). O último cuja data já chegou é o que vale.
_PRECOS_BASE: Dict[str, List] = {
    "gemini-3.5-flash-lite": [(date.min, {"entrada_texto": 0.30, "entrada_audio": 0.30, "saida_texto": 2.50})],
    "gemini-3.1-flash-lite": [(date.min, {"entrada_texto": 0.25, "entrada_audio": 0.50, "saida_texto": 1.50})],
    "gemini-3.8-flash": [
        (date.min, {"entrada_texto": 0.75, "entrada_audio": 0.75, "saida_texto": 3.75}),
        (date(2027, 1, 1), {"entrada_texto": 1.50, "entrada_audio": 1.50, "saida_texto": 7.50}),
    ],
    "gemini-3.6-flash": [
        (date.min, {"entrada_texto": 0.75, "entrada_audio": 0.75, "saida_texto": 3.75}),
        (date(2027, 1, 1), {"entrada_texto": 1.50, "entrada_audio": 1.50, "saida_texto": 7.50}),
    ],
    "gemini-3-flash-preview": [(date.min, {"entrada_texto": 0.50, "entrada_audio": 1.00, "saida_texto": 3.00})],
    "gemini-3.1-flash-tts-preview": [(date.min, {"entrada_texto": 1.00, "saida_audio": 20.00})],
    "gemini-3.8-flash-tts": [
        (date.min, {"entrada_texto": 0.50, "saida_audio": 9.00}),
        (date(2027, 1, 1), {"entrada_texto": 1.00, "saida_audio": 18.00}),
    ],
    "gemini-3.1-flash-live-preview": [(date.min, {
        "entrada_texto": 0.75, "entrada_audio": 3.00, "entrada_outros": 1.00,
        "saida_texto": 4.50, "saida_audio": 12.00})],
    "gemini-embedding-001": [(date.min, {"entrada_texto": 0.15})],
}


def _precos_extra() -> Dict[str, List]:
    try:
        extra = json.loads(os.getenv("PRECOS_GEMINI_JSON", "") or "{}")
        return {k: [(date.min, v)] for k, v in extra.items() if isinstance(v, dict)}
    except (ValueError, TypeError):
        print("⚠️ [Custo IA] PRECOS_GEMINI_JSON inválido — ignorado.")
        return {}


def _limpar_nome(modelo: Optional[str]) -> str:
    return (modelo or "").strip().removeprefix("models/")


def preco(modelo: Optional[str], dia: Optional[date] = None) -> Optional[Dict[str, float]]:
    """Preços do modelo no dia, ou None. Aceita versões com sufixo (ex. "gemini-3.5-flash-lite-001")."""
    nome = _limpar_nome(modelo)
    if not nome:
        return None
    tabela = {**_PRECOS_BASE, **_precos_extra()}
    dia = dia or datetime.now(timezone.utc).date()
    candidatos = [k for k in tabela if nome == k or nome.startswith(k + "-")]
    if not candidatos:
        return None
    periodos = tabela[max(candidatos, key=len)]
    validos = [p for desde, p in periodos if desde <= dia]
    return validos[-1] if validos else None


def calcular(precos: Optional[Dict[str, float]], tokens: Dict[str, int]) -> Optional[float]:
    if precos is None:
        return None
    total = 0.0
    for campo, n in tokens.items():
        if not n:
            continue
        # entrada_outros sem preço próprio cai no de texto; áudio sem preço próprio também
        p = precos.get(campo)
        if p is None and campo.startswith("entrada_"):
            p = precos.get("entrada_texto")
        if p is None and campo.startswith("saida_"):
            p = precos.get("saida_texto") if campo == "saida_audio" else precos.get("saida_audio")
        if p is None:
            return None
        total += n * p / 1_000_000
    return round(total, 8)


def _modalidade(item) -> str:
    m = getattr(item, "modality", None)
    nome = (getattr(m, "value", None) or getattr(m, "name", None) or str(m or "")).upper()
    if "AUDIO" in nome:
        return "audio"
    if "TEXT" in nome:
        return "texto"
    return "outros"


def tokens_do_uso(uso, saida_padrao: str = "texto") -> Dict[str, int]:
    """usage_metadata -> {entrada_texto, entrada_audio, entrada_outros, saida_texto, saida_audio}.
    Sem detalhe por modalidade, a entrada conta como texto e a saída como `saida_padrao`."""
    t = {"entrada_texto": 0, "entrada_audio": 0, "entrada_outros": 0, "saida_texto": 0, "saida_audio": 0}
    if uso is None:
        return t
    entrada = (getattr(uso, "prompt_token_count", 0) or 0) + (getattr(uso, "tool_use_prompt_token_count", 0) or 0)
    detalhes = list(getattr(uso, "prompt_tokens_details", None) or []) + \
        list(getattr(uso, "tool_use_prompt_tokens_details", None) or [])
    if detalhes:
        for d in detalhes:
            t["entrada_" + _modalidade(d)] += getattr(d, "token_count", 0) or 0
        resto = entrada - sum(t[k] for k in ("entrada_texto", "entrada_audio", "entrada_outros"))
        if resto > 0:
            t["entrada_texto"] += resto
    else:
        t["entrada_texto"] = entrada

    saida = getattr(uso, "candidates_token_count", None)
    if saida is None:
        saida = getattr(uso, "response_token_count", None)
    saida = saida or 0
    det_saida = list(getattr(uso, "candidates_tokens_details", None) or getattr(uso, "response_tokens_details", None) or [])
    if det_saida:
        for d in det_saida:
            mod = _modalidade(d)
            t["saida_audio" if mod == "audio" else "saida_texto"] += getattr(d, "token_count", 0) or 0
        resto = saida - t["saida_texto"] - t["saida_audio"]
        if resto > 0:
            t["saida_" + saida_padrao] += resto
    else:
        t["saida_" + saida_padrao] += saida
    # O raciocínio ("thinking") é cobrado como saída de texto.
    t["saida_texto"] += getattr(uso, "thoughts_token_count", 0) or 0
    return t


def registar(canal: str, modelo: str, uso=None, modelo_versao: Optional[str] = None,
             sessao: Optional[str] = None, tokens: Optional[Dict[str, int]] = None,
             estimado: bool = False, saida_padrao: str = "texto") -> None:
    """Grava o uso de uma chamada. Nunca lança: falhar a medição não pode falhar o chat."""
    try:
        t = tokens if tokens is not None else tokens_do_uso(uso, saida_padrao)
        if not any(t.values()):
            return
        versao = _limpar_nome(modelo_versao) or None
        custo = calcular(preco(versao) or preco(modelo), t)
        telemetry.enfileirar("uso", {
            "canal": canal, "modelo": _limpar_nome(modelo)[:80], "modelo_versao": (versao or "")[:80] or None,
            "sessao": sessao, "estimado": estimado, "custo_usd": custo,
            **{k: int(v or 0) for k, v in t.items()},
        })
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [Custo IA] Falha ao registar uso ({canal}): {e}")


def registar_resposta(canal: str, modelo: str, resposta, saida_padrao: str = "texto") -> None:
    """Atalho para uma resposta de generate_content (ou o último trecho de um stream)."""
    if resposta is None:
        return
    registar(canal, modelo, getattr(resposta, "usage_metadata", None),
             modelo_versao=getattr(resposta, "model_version", None), saida_padrao=saida_padrao)


def registar_embeddings(modelo: str, textos: Iterable[str]) -> None:
    caracteres = sum(len(t or "") for t in textos)
    registar(PESQUISA, modelo, tokens={"entrada_texto": max(1, caracteres // 4)}, estimado=True)


def nova_sessao() -> str:
    return uuid.uuid4().hex[:16]


# ── Agregação para o painel ─────────────────────────────────────────────────

_CAMPOS = ("entrada_texto", "entrada_audio", "entrada_outros", "saida_texto", "saida_audio")


def _somar_ligacao(linhas: List) -> List:
    """Linhas de uma ligação de tempo real. Se TODOS os contadores nunca descem de uma mensagem para a
    seguinte (com 3+ mensagens), o Google está a mandar o acumulado da ligação: conta só a última.
    Senão, cada mensagem é um turno e somam-se todas."""
    if len(linhas) < 3:
        return linhas
    ordenadas = sorted(linhas, key=lambda l: (l.criado_em, l.id))
    acumulado = all(
        getattr(b, c) >= getattr(a, c) for a, b in zip(ordenadas, ordenadas[1:]) for c in _CAMPOS
    ) and any(getattr(ordenadas[-1], c) > getattr(ordenadas[0], c) for c in _CAMPOS)
    return [ordenadas[-1]] if acumulado else linhas


def resumir(linhas: List) -> Dict:
    """Custo por canal, por modelo e por dia, a partir de linhas de ia_uso."""
    por_sessao: Dict[str, List] = {}
    contadas = []
    for l in linhas:
        if l.canal == TEMPO_REAL and l.sessao:
            por_sessao.setdefault(l.sessao, []).append(l)
        else:
            contadas.append(l)
    for grupo in por_sessao.values():
        contadas.extend(_somar_ligacao(grupo))

    canais = {c: {"custo_usd": 0.0, "chamadas": 0, "tokens_entrada": 0, "tokens_saida": 0} for c in CANAIS}
    modelos: Dict[str, Dict] = {}
    por_dia: Dict[str, float] = {}
    sem_preco = set()
    estimado = False
    for l in contadas:
        c = canais.setdefault(l.canal, {"custo_usd": 0.0, "chamadas": 0, "tokens_entrada": 0, "tokens_saida": 0})
        c["chamadas"] += 1
        c["tokens_entrada"] += l.entrada_texto + l.entrada_audio + l.entrada_outros
        c["tokens_saida"] += l.saida_texto + l.saida_audio
        nome = l.modelo_versao or l.modelo or "?"
        m = modelos.setdefault(nome, {"modelo": nome, "canal": l.canal, "custo_usd": 0.0, "chamadas": 0})
        m["chamadas"] += 1
        estimado = estimado or bool(l.estimado)
        if l.custo_usd is None:
            sem_preco.add(nome)
            continue
        c["custo_usd"] += l.custo_usd
        m["custo_usd"] += l.custo_usd
        criado = l.criado_em if l.criado_em.tzinfo else l.criado_em.replace(tzinfo=timezone.utc)
        dia = criado.date().isoformat()
        por_dia[dia] = por_dia.get(dia, 0.0) + l.custo_usd
    for c in canais.values():
        c["custo_usd"] = round(c["custo_usd"], 4)
    total = round(sum(c["custo_usd"] for c in canais.values()), 4)
    return {
        "total_usd": total,
        "por_canal": canais,
        "por_modelo": sorted(({**m, "custo_usd": round(m["custo_usd"], 4)} for m in modelos.values()),
                             key=lambda m: -m["custo_usd"]),
        "por_dia": {d: round(v, 4) for d, v in sorted(por_dia.items())},
        "modelos_sem_preco": sorted(sem_preco),
        "ligacoes_tempo_real": len(por_sessao),
    }
