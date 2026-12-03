// Rendering simples (sem framework): cada chamada a render() reconstrói o HTML do ecrã
// atual a partir de `state` (app.js) e volta a ligar os eventos. Suficiente para um app
// deste tamanho — a lista de rotas muda a cada 8s (ROUTES_POLL_MS), nunca é grande.

function render() {
  const app = document.getElementById("app");
  if (!state.session) {
    app.innerHTML = state.showRegister ? registerHtml() : loginHtml();
    wireAuthForm();
    return;
  }
  const openRoute = getOpenRoute();
  if (openRoute && !routeIsOffer(openRoute)) {
    app.innerHTML = routeHtml(openRoute);
    wireRouteScreen(openRoute);
  } else {
    app.innerHTML = homeHtml();
    wireHomeScreen();
  }
}

// ── Auxiliares de apresentação ───────────────────────────────────────────────────────────
function escapeHtml(value) {
  return String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
  );
}

function formatEuro(value) {
  return new Intl.NumberFormat("pt-PT", { style: "currency", currency: "EUR" }).format(value || 0);
}

function statusLabel(status) {
  if (status === DriverStatus.ACTIVE) return "Conta ativa";
  if (status === DriverStatus.STRIPE_PENDING) return "Pagamentos pendentes";
  return "Conta pendente";
}

function openMaps(lat, lng) {
  if (lat == null || lng == null) return;
  window.open(`https://www.google.com/maps/dir/?api=1&destination=${lat},${lng}`, "_blank", "noopener");
}

// ── Login / registo ──────────────────────────────────────────────────────────────────────
function loginHtml() {
  return `
    <div class="auth-screen">
      <div class="auth-card">
        <h1 class="logo">Koma<span>Partner</span></h1>
        <p class="subtitle">Entrar na sua conta de estafeta</p>
        ${state.authError ? `<div class="error-banner">${escapeHtml(state.authError)}</div>` : ""}
        <form id="login-form">
          <label>Email
            <input type="email" name="login" autocomplete="username" required />
          </label>
          <label>Palavra-passe
            <input type="password" name="password" autocomplete="current-password" required />
          </label>
          <button type="submit" class="btn-primary full" ${state.authLoading ? "disabled" : ""}>
            ${state.authLoading ? "A entrar…" : "Entrar"}
          </button>
        </form>
        <button class="btn-link" id="go-register">Criar conta</button>
      </div>
    </div>`;
}

function registerHtml() {
  const options = VEHICLE_TYPES.map((v) => `<option value="${v.value}">${v.label}</option>`).join("");
  return `
    <div class="auth-screen">
      <div class="auth-card">
        <h1 class="logo">Koma<span>Partner</span></h1>
        <p class="subtitle">Criar conta de estafeta</p>
        ${state.authError ? `<div class="error-banner">${escapeHtml(state.authError)}</div>` : ""}
        <form id="register-form">
          <label>Nome
            <input type="text" name="name" required />
          </label>
          <label>Telemóvel
            <input type="tel" name="phone" required />
          </label>
          <label>Email (é o seu login)
            <input type="email" name="email" required />
          </label>
          <label>Palavra-passe
            <input type="password" name="password" minlength="6" required />
          </label>
          <label>Veículo
            <select name="vehicle" required>
              <option value="" disabled selected>Escolha o veículo</option>
              ${options}
            </select>
          </label>
          <label id="plate-field">Matrícula
            <input type="text" name="plate" />
          </label>
          <button type="submit" class="btn-primary full" ${state.authLoading ? "disabled" : ""}>
            ${state.authLoading ? "A criar…" : "Criar conta"}
          </button>
        </form>
        <button class="btn-link" id="go-login">Já tenho conta</button>
      </div>
    </div>`;
}

function wireAuthForm() {
  const loginForm = document.getElementById("login-form");
  if (loginForm) {
    loginForm.addEventListener("submit", (event) => {
      event.preventDefault();
      const data = new FormData(loginForm);
      doLogin(String(data.get("login") || ""), String(data.get("password") || ""));
    });
  }

  const registerForm = document.getElementById("register-form");
  if (registerForm) {
    registerForm.addEventListener("submit", (event) => {
      event.preventDefault();
      const data = new FormData(registerForm);
      const vehicle = VEHICLE_TYPES.find((v) => v.value === data.get("vehicle"));
      doRegister({
        name: String(data.get("name") || ""),
        phone: String(data.get("phone") || ""),
        email: String(data.get("email") || ""),
        password: String(data.get("password") || ""),
        vehicle,
        plate: String(data.get("plate") || ""),
      });
    });
    const vehicleSelect = registerForm.querySelector('select[name="vehicle"]');
    const plateField = document.getElementById("plate-field");
    const syncPlate = () => {
      const vehicle = VEHICLE_TYPES.find((v) => v.value === vehicleSelect.value);
      plateField.style.display = vehicle && !vehicle.needsPlate ? "none" : "";
    };
    vehicleSelect.addEventListener("change", syncPlate);
    syncPlate();
  }

  const goRegister = document.getElementById("go-register");
  if (goRegister) {
    goRegister.addEventListener("click", () => {
      state.showRegister = true;
      state.authError = null;
      render();
    });
  }
  const goLogin = document.getElementById("go-login");
  if (goLogin) {
    goLogin.addEventListener("click", () => {
      state.showRegister = false;
      state.authError = null;
      render();
    });
  }
}

// ── Ecrã principal ───────────────────────────────────────────────────────────────────────
function homeHtml() {
  const session = state.session;
  const offers = state.routes.filter(routeIsOffer);
  const active = state.routes.filter((r) => !routeIsOffer(r));
  const needsPayments = session.status !== DriverStatus.ACTIVE;
  return `
    <div class="app-shell">
      <header class="topbar">
        <div>
          <div class="topbar-name">${escapeHtml(session.name || "Estafeta")}</div>
          <div class="topbar-status">${statusLabel(session.status)}</div>
        </div>
        <button class="btn-link light" id="logout-btn">Sair</button>
      </header>
      <main class="content">
        ${needsPayments ? paymentsCardHtml(session.status) : ""}
        ${onlineCardHtml()}
        ${offers.length ? `<h2 class="section-title">NOVAS OFERTAS</h2>${offers.map(offerCardHtml).join("")}` : ""}
        ${active.length ? `<h2 class="section-title">AS SUAS ENTREGAS</h2>${active.map(activeCardHtml).join("")}` : ""}
        ${!offers.length && !active.length ? emptyStateHtml() : ""}
      </main>
    </div>`;
}

function paymentsCardHtml(status) {
  if (status === DriverStatus.STRIPE_PENDING) {
    return `
      <div class="card">
        <div class="card-title">Falta configurar os pagamentos</div>
        <p class="hint">Termine a verificação da Stripe para começar a receber as entregas.</p>
        <div class="row-buttons">
          <button class="btn-secondary" id="payments-setup-btn" ${state.busy ? "disabled" : ""}>Abrir Stripe</button>
          <button class="btn-primary" id="payments-check-btn" ${state.busy ? "disabled" : ""}>Já concluí</button>
        </div>
      </div>`;
  }
  return `
    <div class="card">
      <div class="card-title">Falta configurar os pagamentos</div>
      <p class="hint">Indique à Stripe onde quer receber o que ganhar nas entregas.</p>
      <button class="btn-primary full" id="payments-setup-btn" ${state.busy ? "disabled" : ""}>Configurar pagamentos</button>
    </div>`;
}

function onlineCardHtml() {
  const online = state.online;
  return `
    <div class="card ${online ? "highlight-green" : ""}">
      <div class="online-row">
        <span class="dot ${online ? "on" : ""}"></span>
        <div class="online-text">
          <div class="online-title">${online ? "Disponível" : "Indisponível"}</div>
          ${online ? `<div class="muted small">${state.hasLocation ? "A partilhar a localização." : "A obter a localização…"}</div>` : ""}
        </div>
        <label class="switch">
          <input type="checkbox" id="online-toggle" ${online ? "checked" : ""} />
          <span class="slider"></span>
        </label>
      </div>
      ${online ? `<p class="hint">Mantenha esta página aberta e o ecrã ligado — ao contrário da app, o navegador só envia a localização enquanto a vir desta forma.</p>` : ""}
    </div>`;
}

function offerCardHtml(route) {
  return `
    <div class="card highlight-gold">
      <div class="card-title">${escapeHtml(route.customer_name || "Cliente")}</div>
      <div class="muted">${escapeHtml(route.delivery_address || "Morada indisponível")}</div>
      <div class="amount small">${formatEuro(route.estimated_fee)}</div>
      <div class="row-buttons">
        <button class="btn-secondary danger" data-reject="${route.route_gid}" ${state.busy ? "disabled" : ""}>Recusar</button>
        <button class="btn-primary" data-accept="${route.route_gid}" ${state.busy ? "disabled" : ""}>Aceitar</button>
      </div>
    </div>`;
}

function activeCardHtml(route) {
  return `
    <div class="card">
      <div class="card-title">${escapeHtml(route.customer_name || "Cliente")}</div>
      <div class="muted">${escapeHtml(route.delivery_address || "Morada indisponível")}</div>
      <div class="amount small">${formatEuro(route.estimated_fee)}</div>
      <button class="btn-primary full" data-open-route="${route.route_gid}">Abrir rota</button>
    </div>`;
}

function emptyStateHtml() {
  return `
    <div class="card empty">
      <div class="card-title">Sem entregas de momento</div>
      <p class="hint">Fique disponível para começar a receber ofertas.</p>
    </div>`;
}

function wireHomeScreen() {
  document.getElementById("logout-btn").addEventListener("click", logout);

  const toggle = document.getElementById("online-toggle");
  if (toggle) toggle.addEventListener("change", (event) => setAvailability(event.target.checked));

  const setupBtn = document.getElementById("payments-setup-btn");
  if (setupBtn) setupBtn.addEventListener("click", openPaymentsSetup);
  const checkBtn = document.getElementById("payments-check-btn");
  if (checkBtn) checkBtn.addEventListener("click", checkPaymentsSetup);

  document.querySelectorAll("[data-accept]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const route = state.routes.find((r) => r.route_gid === btn.dataset.accept);
      if (route) acceptRoute(route);
    });
  });
  document.querySelectorAll("[data-reject]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const route = state.routes.find((r) => r.route_gid === btn.dataset.reject);
      if (route) rejectRoute(route);
    });
  });
  document.querySelectorAll("[data-open-route]").forEach((btn) => {
    btn.addEventListener("click", () => openRoute(btn.dataset.openRoute));
  });
}

// ── Ecrã da rota ─────────────────────────────────────────────────────────────────────────
function routeHtml(route) {
  const stops = route.stops || [];
  const canComplete = allPickedUp(route);
  return `
    <div class="app-shell">
      <header class="topbar">
        <button class="btn-link light" id="back-btn">← Voltar</button>
        <div class="topbar-name">${escapeHtml(route.customer_name || "Cliente")}</div>
      </header>
      <main class="content">
        <div class="card highlight-gold">
          <div class="muted">Ganho estimado</div>
          <div class="amount">${formatEuro(route.estimated_fee)}</div>
        </div>
        <h2 class="section-title">RECOLHAS</h2>
        ${stops.map((stop, idx) => stopCardHtml(route, stop, idx)).join("")}
        <div class="card ${canComplete ? "highlight-green" : ""}">
          <div class="card-title">${escapeHtml(route.customer_name || "Cliente")}</div>
          <div class="muted">${escapeHtml(route.delivery_address || "Morada indisponível")}</div>
          <div class="row-buttons">
            <button class="btn-secondary" id="navigate-customer" ${route.delivery_latitude == null ? "disabled" : ""}>Navegar</button>
            <button class="btn-primary" id="deliver-btn" ${canComplete && !state.busy ? "" : "disabled"}>Entregue</button>
          </div>
          <p class="hint">${canComplete
            ? "Peça ao cliente o código do pedido para confirmar a entrega."
            : "Recolha todos os pedidos antes de entregar."}</p>
        </div>
      </main>
    </div>
    ${state.askCode ? codeDialogHtml() : ""}`;
}

function stopCardHtml(route, stop, idx) {
  const cancelled = isCancelled(stop);
  const arrived = isArrived(stop);
  const pickedUp = isPickedUp(stop);
  const done = pickedUp || cancelled;
  const badge = cancelled ? "✕" : pickedUp ? "✓" : String(idx + 1);

  let body = "";
  if (cancelled) {
    body = `<p class="hint">Este pedido foi cancelado — não precisa de o recolher.</p>`;
  } else if (!pickedUp) {
    const canAct = stop.sub_order_id != null && !state.busy;
    body = `
      <div class="row-buttons">
        <button class="btn-secondary" data-navigate-stop="${idx}" ${stop.restaurant_latitude == null ? "disabled" : ""}>Navegar</button>
        ${arrived
          ? `<button class="btn-primary" data-pickedup="${stop.sub_order_id}" ${canAct ? "" : "disabled"}>Recolhido</button>`
          : `<button class="btn-primary alt" data-arrived="${stop.sub_order_id}" ${canAct ? "" : "disabled"}>Cheguei</button>`}
      </div>
      ${arrived ? `<p class="hint success">Chegou ao restaurante. Confirme quando tiver o pedido.</p>` : ""}`;
  }

  return `
    <div class="card stop-card">
      <div class="stop-row">
        <div class="stop-badge ${done ? "done" : ""}">${badge}</div>
        <div class="stop-name ${done ? "muted" : ""}">${escapeHtml(stop.restaurant_name || "Restaurante")}</div>
      </div>
      ${body}
    </div>`;
}

function codeDialogHtml() {
  return `
    <div class="modal-backdrop">
      <div class="modal">
        <h3>Código de entrega</h3>
        <p class="hint">Peça ao cliente o código que aparece no app Koma.</p>
        <input type="text" inputmode="numeric" id="code-input" placeholder="000000000" value="${escapeHtml(state.codeValue)}" />
        <div class="row-buttons">
          <button class="btn-link" id="code-cancel">Cancelar</button>
          <button class="btn-primary" id="code-confirm" ${state.codeValue ? "" : "disabled"}>Confirmar entrega</button>
        </div>
      </div>
    </div>`;
}

function wireRouteScreen(route) {
  document.getElementById("back-btn").addEventListener("click", () => {
    state.openRouteGid = null;
    render();
  });

  const navCustomer = document.getElementById("navigate-customer");
  if (navCustomer) {
    navCustomer.addEventListener("click", () => openMaps(route.delivery_latitude, route.delivery_longitude));
  }

  const deliverBtn = document.getElementById("deliver-btn");
  if (deliverBtn) {
    deliverBtn.addEventListener("click", () => {
      state.askCode = true;
      state.codeValue = "";
      render();
    });
  }

  document.querySelectorAll("[data-navigate-stop]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const stop = (route.stops || [])[Number(btn.dataset.navigateStop)];
      if (stop) openMaps(stop.restaurant_latitude, stop.restaurant_longitude);
    });
  });
  document.querySelectorAll("[data-arrived]").forEach((btn) => {
    btn.addEventListener("click", () => markArrived(route, Number(btn.dataset.arrived)));
  });
  document.querySelectorAll("[data-pickedup]").forEach((btn) => {
    btn.addEventListener("click", () => markPickedUp(route, Number(btn.dataset.pickedup)));
  });

  if (state.askCode) {
    const input = document.getElementById("code-input");
    const confirmBtn = document.getElementById("code-confirm");
    const cancelBtn = document.getElementById("code-cancel");
    input.addEventListener("input", (event) => {
      state.codeValue = event.target.value;
      confirmBtn.disabled = !event.target.value;
    });
    confirmBtn.addEventListener("click", () => {
      const code = state.codeValue;
      state.askCode = false;
      completeRoute(route, code);
    });
    cancelBtn.addEventListener("click", () => {
      state.askCode = false;
      render();
    });
    input.focus();
  }
}
