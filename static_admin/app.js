// Painel do CTO — fala só com /admin/api/* (mesma origem). Os dados entram na página sempre por
// textContent (nunca innerHTML): nomes de restaurantes e motivos vêm da base e não são de confiança.
"use strict";

const CHAVE_TOKEN = "koma_admin_token";
let dias = 7;
let restaurante = "";  // gid escolhido no filtro da secção Pedidos ("" = todos)

const $ = (id) => document.getElementById(id);
const eur = new Intl.NumberFormat("pt-PT", { style: "currency", currency: "EUR" });
const int = new Intl.NumberFormat("pt-PT");
const pct = (v) => (v == null ? "—" : (v * 100).toLocaleString("pt-PT", { maximumFractionDigits: 1 }) + "%");
const ms = (v) => (v == null ? "—" : v >= 1000 ? (v / 1000).toLocaleString("pt-PT", { maximumFractionDigits: 1 }) + " s" : Math.round(v) + " ms");
const min = (v) => (v == null ? "—" : Math.round(v) + " min");
const data = (iso) => (iso ? new Date(iso).toLocaleString("pt-PT", { dateStyle: "short", timeStyle: "short" }) : "—");

function token() { try { return sessionStorage.getItem(CHAVE_TOKEN); } catch { return null; } }
function guardarToken(t) { try { t ? sessionStorage.setItem(CHAVE_TOKEN, t) : sessionStorage.removeItem(CHAVE_TOKEN); } catch { /* sem storage */ } }

function el(tag, props = {}, filhos = []) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else n.setAttribute(k, v);
  }
  for (const f of [].concat(filhos)) if (f != null) n.append(f);
  return n;
}
const limpar = (n) => { n.replaceChildren(); return n; };

async function api(caminho, opcoes = {}) {
  const cab = { "Content-Type": "application/json" };
  const t = token();
  if (t) cab.Authorization = "Bearer " + t;
  const r = await fetch("/admin/api" + caminho, { ...opcoes, headers: cab });
  if (r.status === 401 && caminho !== "/login") { sair(); throw new Error("Sessão expirada"); }
  const corpo = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(corpo.detail || "Erro " + r.status);
  return corpo;
}

// ── Login ───────────────────────────────────────────────────────────────────
$("form-login").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  $("erro-login").textContent = "";
  try {
    const r = await api("/login", { method: "POST", body: JSON.stringify({
      login: f.get("login"), senha: f.get("senha"), codigo: f.get("codigo") }) });
    guardarToken(r.token);
    e.target.reset();
    mostrarPainel(r.login);
  } catch (err) {
    $("erro-login").textContent = err.message;
  }
});

function sair() {
  guardarToken(null);
  $("ecra-painel").hidden = true;
  $("ecra-login").hidden = false;
}
$("sair").addEventListener("click", sair);

function mostrarPainel(login) {
  $("ecra-login").hidden = true;
  $("ecra-painel").hidden = false;
  $("quem").textContent = login;
  carregar();
}

document.querySelectorAll(".segmentos button").forEach((b) => b.addEventListener("click", () => {
  dias = Number(b.dataset.dias);
  document.querySelectorAll(".segmentos button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
  carregar();
}));
$("recarregar").addEventListener("click", () => carregar());

async function carregar() {
  $("estado").textContent = "A carregar…";
  try {
    const [r, a, f] = await Promise.all([
      api("/resumo?dias=" + dias), api("/auditoria"),
      restaurante ? api(urlFunil()) : Promise.resolve(null),
    ]);
    desenharDinheiro(r.dinheiro);
    desenharFunil(f || r.funil);
    desenharIA(r.ia);
    desenharAuditoria(a.eventos);
    $("estado").textContent = "Atualizado " + data(r.gerado_em) + " · desde " + data(r.desde);
  } catch (err) {
    $("estado").textContent = "Falhou: " + err.message;
  }
}

// ── Filtro por restaurante ─────────────────────────────────────────────────
function urlFunil() {
  return "/funil?dias=" + dias + (restaurante ? "&restaurante=" + encodeURIComponent(restaurante) : "");
}

async function escolherRestaurante(gid) {
  restaurante = gid || "";
  $("filtro-restaurante").value = restaurante;
  $("estado").textContent = "A carregar…";
  try {
    desenharFunil(await api(urlFunil()));
    $("estado").textContent = "";
    $("t-funil").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (err) {
    $("estado").textContent = "Falhou: " + err.message;
  }
}
$("filtro-restaurante").addEventListener("change", (e) => escolherRestaurante(e.target.value));

// Opções = restaurantes com pedidos no período; o escolhido fica mesmo que não tenha nenhum.
function preencherFiltro(f) {
  const sel = $("filtro-restaurante");
  const opcoes = f.por_restaurante.filter((l) => l.gid).map((l) => ({ gid: l.gid, nome: l.restaurante }));
  if (f.restaurante && !opcoes.some((o) => o.gid === f.restaurante.gid)) opcoes.push({ gid: f.restaurante.gid, nome: f.restaurante.nome });
  opcoes.sort((a, b) => a.nome.localeCompare(b.nome, "pt"));
  limpar(sel).append(el("option", { value: "", text: "Todos" }),
    ...opcoes.map((o) => el("option", { value: o.gid, text: o.nome })));
  sel.value = restaurante;
}

// ── Peças ───────────────────────────────────────────────────────────────────
function kpi(rotulo, valor, nota) {
  return el("div", { class: "cartao kpi" }, [
    el("div", { class: "rotulo", text: rotulo }),
    el("div", { class: "valor", text: valor }),
    nota ? el("div", { class: "nota", text: nota }) : null,
  ]);
}

function selo(nivel, texto) { return el("span", { class: "selo " + nivel, text: texto }); }

function tabela(colunas, linhas, opcoes = {}) {
  if (!linhas.length) return el("p", { class: "vazio", text: "Nada a mostrar." });
  const cab = el("tr", {}, colunas.map((c) => el("th", { class: c.num ? "num" : "", text: c.titulo })));
  const corpo = linhas.map((l) => el("tr", { class: opcoes.linhaClasse ? opcoes.linhaClasse(l) : "" }, colunas.map((c) => {
    const v = c.fmt ? c.fmt(l[c.campo], l) : l[c.campo];
    return el("td", { class: c.num ? "num" : "" }, v instanceof Node ? v : String(v ?? "—"));
  })));
  return el("div", { class: "tabela-wrap" }, el("table", {}, [el("thead", {}, cab), el("tbody", {}, corpo)]));
}

// Um cartão de alerta: verde quando a lista está vazia, vermelho/amarelo quando há casos.
function alerta(titulo, linhas, colunas, nivelSeHouver = "critico", explicacao = "") {
  const estado = linhas.length ? selo(nivelSeHouver, int.format(linhas.length) + (linhas.length >= 50 ? "+" : "")) : selo("bom", "OK");
  return el("div", { class: "cartao" }, [
    el("div", { class: "cabeca-alerta" }, [el("h3", { text: titulo }), estado]),
    explicacao ? el("p", { class: "tenue", text: explicacao }) : null,
    linhas.length ? tabela(colunas, linhas) : null,
  ]);
}

// Barras por dia, uma série, com dica ao passar o rato. Sem bibliotecas (CSP só 'self').
function barrasPorDia(alvo, serie, unidade) {
  limpar(alvo);
  const NS = "http://www.w3.org/2000/svg";
  const L = 600, A = 160, mE = 28, mB = 20, mT = 8;
  const max = Math.max(1, ...serie.map((p) => p.valor));
  const passo = (L - mE) / Math.max(1, serie.length);
  const larg = Math.max(2, Math.min(28, passo - 2));
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", `0 0 ${L} ${A}`);
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", serie.map((p) => `${p.dia}: ${p.valor} ${unidade}`).join("; "));
  const y = (v) => A - mB - (v / max) * (A - mB - mT);
  for (const v of [0, max / 2, max]) {
    const g = document.createElementNS(NS, "line");
    Object.entries({ x1: mE, x2: L, y1: y(v), y2: y(v), class: "linha-grelha" }).forEach(([k, val]) => g.setAttribute(k, val));
    const t = document.createElementNS(NS, "text");
    Object.entries({ x: mE - 4, y: y(v) + 3, "text-anchor": "end", class: "eixo" }).forEach(([k, val]) => t.setAttribute(k, val));
    t.textContent = int.format(Math.round(v));
    svg.append(g, t);
  }
  const dica = $("dica");
  serie.forEach((p, i) => {
    const x = mE + i * passo + (passo - larg) / 2;
    const grupo = document.createElementNS(NS, "g");
    const alto = Math.max(p.valor ? 2 : 0, A - mB - y(p.valor));
    const r = Math.min(4, larg / 2, alto);
    const barra = document.createElementNS(NS, "path");
    // topo arredondado, base reta no eixo
    barra.setAttribute("d", `M${x},${A - mB} V${A - mB - alto + r} Q${x},${A - mB - alto} ${x + r},${A - mB - alto} H${x + larg - r} Q${x + larg},${A - mB - alto} ${x + larg},${A - mB - alto + r} V${A - mB} Z`);
    barra.setAttribute("class", "barra");
    const zona = document.createElementNS(NS, "rect");
    Object.entries({ x: mE + i * passo, y: 0, width: passo, height: A, class: "alvo" }).forEach(([k, val]) => zona.setAttribute(k, val));
    zona.addEventListener("mousemove", (ev) => {
      dica.hidden = false;
      dica.textContent = `${new Date(p.dia + "T12:00:00").toLocaleDateString("pt-PT", { weekday: "short", day: "numeric", month: "short" })}: ${int.format(p.valor)} ${unidade}`;
      dica.style.left = ev.clientX + 12 + "px";
      dica.style.top = ev.clientY + 12 + "px";
    });
    zona.addEventListener("mouseleave", () => { dica.hidden = true; });
    grupo.append(barra, zona);
    svg.append(grupo);
    const cada = Math.ceil(serie.length / 8);
    if (i % cada === 0 || i === serie.length - 1) {
      const t = document.createElementNS(NS, "text");
      Object.entries({ x: x + larg / 2, y: A - 6, "text-anchor": "middle", class: "eixo" }).forEach(([k, val]) => t.setAttribute(k, val));
      t.textContent = p.dia.slice(8, 10) + "/" + p.dia.slice(5, 7);
      svg.append(t);
    }
  });
  alvo.append(svg);
}

// ── Secções ─────────────────────────────────────────────────────────────────
function desenharDinheiro(d) {
  limpar($("dinheiro-kpis")).append(
    kpi("Volume pago", eur.format(d.volume_pago), int.format(d.pedidos_pagos) + " pedidos"),
    kpi("Ticket médio", d.ticket_medio == null ? "—" : eur.format(d.ticket_medio)),
    kpi("Taxas de serviço", eur.format(d.taxas_servico), "entrega: " + eur.format(d.taxas_entrega)),
    kpi("Autorizações abertas", int.format(d.autorizacoes_abertas.quantidade), eur.format(d.autorizacoes_abertas.valor) + " retidos"),
    kpi("Estornos", int.format(d.estornos.quantidade), eur.format(d.estornos.valor)),
    kpi("Repasses revertidos", int.format(d.repasses_revertidos.quantidade), eur.format(d.repasses_revertidos.valor)),
  );
  const colPedido = [
    { titulo: "Pedido", campo: "id" }, { titulo: "Criado", campo: "criado_em", fmt: data },
    { titulo: "Estado", campo: "status" }, { titulo: "Pagamento", campo: "payment_status" },
    { titulo: "Total", campo: "total", num: true, fmt: (v) => (v == null ? "—" : eur.format(v)) },
  ];
  limpar($("dinheiro-alertas")).append(
    alerta("Autorizações presas", d.autorizacoes_presas, colPedido, "critico",
      "AUTHORIZED depois do prazo de segurança: o cartão do cliente está retido e o worker devia ter cancelado."),
    alerta("Pagamentos esquecidos", d.pagamentos_esquecidos, colPedido, "aviso",
      "PENDING_PAYMENT há mais de 1 h (últimos 30 dias): o worker de reconciliação já não olha para eles."),
    alerta("Repasses a restaurantes por fazer", d.repasses_restaurantes_pendentes, [
      { titulo: "Pedido", campo: "pedido_id" }, { titulo: "Restaurante", campo: "restaurante" },
      { titulo: "Aceite", campo: "aceite_em", fmt: data },
      { titulo: "Worker", campo: "fora_da_janela_do_worker", fmt: (v) => (v ? "desistiu (>24 h)" : "a tentar") },
      { titulo: "Valor", campo: "valor", num: true, fmt: (v) => (v == null ? "—" : eur.format(v)) },
    ], "critico", "Cliente cobrado, sub-pedido aceite e sem transferência para o restaurante."),
    alerta("Repasses a estafetas por fazer", d.repasses_estafetas_pendentes, [
      { titulo: "Estafeta", campo: "estafeta" }, { titulo: "Concluída", campo: "concluida_em", fmt: data },
      { titulo: "Motivo provável", campo: "motivo_provavel" },
      { titulo: "Worker", campo: "fora_da_janela_do_worker", fmt: (v) => (v ? "desistiu (>7 dias)" : "a tentar") },
      { titulo: "Valor", campo: "valor", num: true, fmt: (v) => (v == null ? "—" : eur.format(v)) },
    ], "aviso", "Rota concluída e entregue sem transferência para o estafeta."),
  );
}

function desenharFunil(f) {
  preencherFiltro(f);
  const so = !!f.restaurante;
  $("funil-titulo").textContent = so ? "Funil · " + f.restaurante.nome : "Funil";
  limpar($("funil-kpis")).append(
    kpi(so ? "Pedidos recebidos" : "Pedidos", int.format(f.etapas[0].valor), int.format(f.cancelados) + " cancelados"),
    kpi("Vendas aceites", eur.format(f.vendas), so ? "sub-pedidos aceites por este restaurante" : "soma dos sub-pedidos aceites"),
    kpi("Até o restaurante aceitar", min(f.minutos_ate_aceite.p50), "p90: " + min(f.minutos_ate_aceite.p90)),
    kpi("Até à entrega", min(f.minutos_ate_entrega.p50), "p90: " + min(f.minutos_ate_entrega.p90)),
    kpi("Expirados sem resposta", int.format(f.sub_pedidos.expirados_sem_resposta),
      "de " + int.format(f.sub_pedidos.total) + " · recusados: " + int.format(f.sub_pedidos.recusados)),
    kpi("Rotas expiradas", pct(f.rotas.taxa_expiradas), int.format(f.rotas.total) + " rotas oferecidas"),
  );
  const base = Math.max(1, f.etapas[0].valor);
  limpar($("funil-etapas")).append(...f.etapas.map((e) => {
    const barra = el("span");
    barra.style.width = (100 * e.valor / base) + "%";
    return el("div", { class: "etapa" }, [
      el("span", { text: e.etapa }), el("div", { class: "barra" }, barra), el("span", { class: "n", text: int.format(e.valor) }),
    ]);
  }));
  barrasPorDia($("funil-dia"), f.por_dia, "pedidos");

  const nomeClicavel = (nome, l) => {
    if (!l.gid) return nome;
    const b = el("button", { class: "ligacao", type: "button", text: nome, title: "Ver só este restaurante" });
    b.addEventListener("click", () => escolherRestaurante(l.gid === restaurante ? "" : l.gid));
    return b;
  };
  const cabecaTabela = el("div", { class: "cabeca-alerta" }, [
    el("h3", { text: "Por restaurante" }),
    so ? (() => { const b = el("button", { class: "secundario", type: "button", text: "Ver todos" });
      b.addEventListener("click", () => escolherRestaurante("")); return b; })() : null,
  ]);
  limpar($("funil-tabelas")).append(
    el("div", { class: "cartao" }, [cabecaTabela, tabela([
      { titulo: "Restaurante", campo: "restaurante", fmt: nomeClicavel },
      { titulo: "Recebidos", campo: "recebidos", num: true },
      { titulo: "Aceites", campo: "aceites", num: true },
      { titulo: "Entregues", campo: "entregues", num: true },
      { titulo: "Expirados", campo: "expirados", num: true },
      { titulo: "Recusados", campo: "recusados", num: true },
      { titulo: "Aceite p50", campo: "minutos_aceite_p50", num: true, fmt: min },
      { titulo: "Vendas", campo: "vendas", num: true, fmt: (v) => eur.format(v) },
    ], f.por_restaurante, { linhaClasse: (l) => (l.gid && l.gid === restaurante ? "escolhido" : "") })]),
    el("div", { class: "cartao" }, [el("h3", { text: so ? "Sub-pedidos por estado" : "Pedidos por estado" }), tabela([
      { titulo: "Estado", campo: "estado" }, { titulo: so ? "Sub-pedidos" : "Pedidos", campo: "n", num: true },
    ], Object.entries(f.por_estado).sort((a, b) => b[1] - a[1]).map(([estado, n]) => ({ estado, n })))]),
  );
}

function desenharIA(ia) {
  const nivel = (v, aviso, critico) => (v == null ? null : v >= critico ? selo("critico", "alto") : v >= aviso ? selo("aviso", "atenção") : selo("bom", "OK"));
  const kpiSelo = (rotulo, valor, nota, s) => { const k = kpi(rotulo, valor, nota); if (s) k.append(s); return k; };
  limpar($("ia-kpis")).append(
    kpi("Turnos de conversa", int.format(ia.turnos), ia.tokens_prompt_medio ? "~" + int.format(ia.tokens_prompt_medio) + " tokens/turno" : null),
    kpi("Tempo de resposta", ms(ia.ms_total.p50), "p95: " + ms(ia.ms_total.p95)),
    kpi("Primeira palavra", ms(ia.ms_primeiro_token.p50), "p95: " + ms(ia.ms_primeiro_token.p95)),
    kpiSelo("Prometeu e não fez", pct(ia.promessa_sem_execucao.taxa),
      int.format(ia.promessa_sem_execucao.quantidade) + " turnos", nivel(ia.promessa_sem_execucao.taxa, 0.02, 0.05)),
    kpiSelo("Preço inventado", pct(ia.divergencia_de_preco.taxa),
      int.format(ia.divergencia_de_preco.quantidade) + " turnos", nivel(ia.divergencia_de_preco.taxa, 0.005, 0.02)),
    kpiSelo("Fallback", pct(ia.fallback.taxa), int.format(ia.fallback.quantidade) + " turnos", nivel(ia.fallback.taxa, 0.03, 0.1)),
  );
  if (ia.turnos) barrasPorDia($("ia-dia"), ia.por_dia, "turnos");
  else limpar($("ia-dia")).append(el("p", { class: "vazio", text: "Ainda sem turnos gravados. A gravação começa com este deploy." }));
  limpar($("ia-fallback")).append(el("h3", { text: "Motivos de fallback e modelos" }), tabela([
    { titulo: "Motivo / modelo", campo: "nome" }, { titulo: "Turnos", campo: "n", num: true },
  ], [
    ...Object.entries(ia.fallback.motivos).map(([nome, n]) => ({ nome: "fallback: " + nome, n })),
    ...Object.entries(ia.por_modelo).map(([nome, n]) => ({ nome: "modelo: " + nome, n })),
  ]));
  limpar($("ia-tabelas")).append(el("div", { class: "cartao" }, [
    el("h3", { text: "Onde a IA falha mais (por restaurante em conversa)" }),
    tabela([
      { titulo: "Restaurante", campo: "restaurante" }, { titulo: "Turnos", campo: "turnos", num: true },
      { titulo: "Prometeu e não fez", campo: "sem_execucao", num: true }, { titulo: "Preço inventado", campo: "preco", num: true },
    ], ia.restaurantes_com_problemas),
  ]));
}

function desenharAuditoria(eventos) {
  limpar($("auditoria")).append(tabela([
    { titulo: "Quando", campo: "quando", fmt: data }, { titulo: "Admin", campo: "admin" },
    { titulo: "Ação", campo: "acao" }, { titulo: "Alvo", campo: "alvo" }, { titulo: "IP", campo: "ip" },
  ], eventos));
}

// ── Arranque ────────────────────────────────────────────────────────────────
(async () => {
  if (!token()) { $("ecra-login").hidden = false; return; }
  try { const r = await api("/eu"); mostrarPainel(r.login); } catch { sair(); }
})();
