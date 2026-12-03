// KomaPartner Web — versão de navegador do app do estafeta (KomaPartner, KMP), para quem
// ainda não tem a app instalada ou prefere o telemóvel/computador no site. Usa a mesma API
// (/drivers/...) e o mesmo token de acesso do servidor (core/acesso.py).
//
// Limitação importante: sem a app nativa, o browser só envia a localização enquanto esta
// página está aberta e visível (sem bloquear o ecrã) — ver aviso em "Disponível" abaixo.

const KEY_GID = "kp_driver_gid";
const KEY_NAME = "kp_driver_name";
const KEY_STATUS = "kp_driver_status";
const KEY_TOKEN = "kp_driver_token";

const ROUTES_POLL_MS = 8000; // oferta expira em 60s no servidor — bem mais curto que isso.
const LOCATION_PUSH_MS = 30000; // despacho só considera estafetas vistos nos últimos 2 min.

const DriverStatus = { PENDING: "PENDING", STRIPE_PENDING: "STRIPE_PENDING", ACTIVE: "ACTIVE" };
const RouteStatus = { OFFERED: "OFFERED", ACCEPTED: "ACCEPTED", IN_PROGRESS: "IN_PROGRESS" };

const VEHICLE_TYPES = [
  { value: "MOTORCYCLE", label: "Mota", needsPlate: true },
  { value: "CAR", label: "Carro", needsPlate: true },
  { value: "BICYCLE", label: "Bicicleta", needsPlate: false },
];

// ── Armazenamento local (localStorage pode falhar em modo privado) ──────────────────────
function safeGet(key) {
  try {
    return localStorage.getItem(key);
  } catch (_e) {
    return null;
  }
}
function safeSet(key, value) {
  try {
    if (value === null || value === undefined) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch (_e) {
    /* modo privado / armazenamento bloqueado: a sessão não persiste, mas a app funciona */
  }
}

function loadSession() {
  const gid = safeGet(KEY_GID);
  const token = safeGet(KEY_TOKEN);
  // Sem gid, ou sessão de antes do token de acesso existir: tem de entrar de novo.
  if (!gid || !token) return null;
  return { gid, name: safeGet(KEY_NAME), status: safeGet(KEY_STATUS), token };
}

function saveSession(session) {
  safeSet(KEY_GID, session ? session.gid : null);
  safeSet(KEY_NAME, session ? session.name : null);
  safeSet(KEY_STATUS, session ? session.status : null);
  safeSet(KEY_TOKEN, session ? session.token : null);
}

function isActive(session) {
  return !!session && session.status === DriverStatus.ACTIVE;
}

// ── Estado único da app ──────────────────────────────────────────────────────────────────
const state = {
  session: loadSession(),
  authLoading: false,
  authError: null,
  online: false,
  hasLocation: false,
  routes: [],
  openRouteGid: null,
  busy: false,
  showRegister: false,
  lastBackgroundError: null,
  askCode: false,
  codeValue: "",
};

let pollTimer = null;
let locationRunning = false;
let lastCoords = null;
let watchId = null;
let wakeLock = null;

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// ── Sessão ───────────────────────────────────────────────────────────────────────────────
function applySession(newSession) {
  saveSession(newSession);
  state.session = newSession;
  Api.setAccessToken(newSession ? newSession.token : null);
  state.lastBackgroundError = null;
}

function startSession(newSession) {
  applySession(newSession);
  state.showRegister = false;
  startPolling();
  render();
}

/** 401: token em falta, expirado (30 dias) ou a senha mudou — a sessão já não vale. */
function endSessionIfRejected(error) {
  if (!(error instanceof ApiError) || !error.isSessionRejected) return false;
  if (state.session) {
    logout();
    state.authError = error.message;
  }
  return true;
}

/** Poll, perfil e GPS: falhas de rede ficam em silêncio; 401 termina a sessão; 403 avisa uma vez. */
function onBackgroundFailure(error) {
  if (endSessionIfRejected(error)) {
    render();
    return;
  }
  if (error instanceof ApiError && error.isForbidden && error.message !== state.lastBackgroundError) {
    state.lastBackgroundError = error.message;
    showToast(error.message);
  }
}

async function doLogin(login, password) {
  if (!login.trim() || !password) {
    state.authError = "Preencha o login e a palavra-passe.";
    render();
    return;
  }
  state.authLoading = true;
  state.authError = null;
  render();
  try {
    const response = await Api.login(login.trim(), password);
    if (!response.authenticated || !response.gid) {
      state.authError = response.message || "Login inválido.";
    } else {
      startSession({ gid: response.gid, name: response.name, status: response.status, token: response.token });
      showToast("Login efetuado com sucesso.");
    }
  } catch (error) {
    state.authError = error.message || "Sem ligação ao servidor.";
  }
  state.authLoading = false;
  render();
}

async function doRegister(form) {
  const { name, phone, email, password, vehicle, plate } = form;
  if (!name.trim() || !phone.trim() || !email.trim()) {
    state.authError = "Preencha o nome, o telemóvel e o email.";
  } else if (!email.includes("@")) {
    state.authError = "Indique um email válido — é o seu login.";
  } else if (password.length < 6) {
    state.authError = "A palavra-passe tem de ter pelo menos 6 caracteres.";
  } else if (!vehicle) {
    state.authError = "Escolha o veículo com que faz entregas.";
  } else if (vehicle.needsPlate && !plate.trim()) {
    state.authError = "Indique a matrícula do veículo.";
  } else {
    state.authError = null;
  }
  if (state.authError) {
    render();
    return;
  }

  state.authLoading = true;
  render();
  const login = email.trim().toLowerCase();
  try {
    const response = await Api.register({
      login,
      password,
      personal_info: { name: name.trim(), phone: phone.trim(), email: login },
      vehicle_info: {
        type: vehicle.value,
        plate: vehicle.needsPlate && plate.trim() ? plate.trim().toUpperCase() : null,
      },
    });
    // O registo não devolve token: entra logo com as mesmas credenciais para o obter. Se
    // falhar, a sessão segue sem token — funciona enquanto a transição do servidor permitir.
    let token = null;
    try {
      const loginResponse = await Api.login(login, password);
      token = loginResponse.token || null;
    } catch (_e) {
      /* sem token por agora; o próximo pedido autenticado pede para entrar de novo */
    }
    startSession({ gid: response.gid, name: response.name || name.trim(), status: response.status, token });
    showToast("Conta criada! Falta configurar os pagamentos.");
  } catch (error) {
    state.authError = error.message || "Sem ligação ao servidor.";
  }
  state.authLoading = false;
  render();
}

function logout() {
  setAvailability(false);
  if (pollTimer) clearTimeout(pollTimer);
  pollTimer = null;
  applySession(null);
  state.routes = [];
  state.openRouteGid = null;
  state.showRegister = false;
}

// ── Perfil / pagamentos ──────────────────────────────────────────────────────────────────
async function refreshProfile() {
  const gid = state.session && state.session.gid;
  if (!gid) return;
  try {
    const profile = await Api.profile(gid);
    const current = state.session;
    if (!current) return;
    const updated = { ...current, name: profile.name || current.name, status: profile.status };
    if (updated.name !== current.name || updated.status !== current.status) applySession(updated);
  } catch (error) {
    onBackgroundFailure(error);
  }
}

async function openPaymentsSetup() {
  await action(async (gid) => {
    const url = await Api.paymentsOnboardingUrl(gid);
    window.open(url, "_blank", "noopener");
    if (state.session && state.session.status !== DriverStatus.ACTIVE) {
      applySession({ ...state.session, status: DriverStatus.STRIPE_PENDING });
    }
  });
}

async function checkPaymentsSetup() {
  await action(async (gid) => {
    const result = await Api.checkPaymentsOnboarding(gid);
    showToast(
      result.onboarding_completed
        ? "Pagamentos configurados — a sua conta está ativa!"
        : "A Stripe ainda não concluiu a verificação. Termine o formulário ou tente daqui a pouco."
    );
    await refreshProfile();
  });
}

// ── Disponibilidade / localização ────────────────────────────────────────────────────────
function setAvailability(online) {
  state.online = online;
  if (watchId !== null) {
    navigator.geolocation.clearWatch(watchId);
    watchId = null;
  }
  releaseWakeLock();
  if (!online) {
    state.hasLocation = false;
    lastCoords = null;
    render();
    return;
  }
  if (!("geolocation" in navigator)) {
    state.authError = null;
    showToast("Este navegador não permite partilhar a localização.");
    state.online = false;
    render();
    return;
  }
  watchId = navigator.geolocation.watchPosition(
    (position) => {
      lastCoords = { latitude: position.coords.latitude, longitude: position.coords.longitude };
    },
    () => {
      /* sem permissão ou sem sinal — a próxima volta do loop tenta de novo */
    },
    { enableHighAccuracy: true, maximumAge: 10000 }
  );
  requestWakeLock();
  if (!locationRunning) locationLoop();
  render();
}

async function locationLoop() {
  locationRunning = true;
  while (state.online) {
    const point = lastCoords;
    state.hasLocation = !!point;
    render();
    const gid = state.session && state.session.gid;
    if (point && gid) {
      try {
        await Api.updateLocation(gid, point.latitude, point.longitude);
      } catch (error) {
        onBackgroundFailure(error);
      }
    }
    // Enquanto o GPS ainda não respondeu, tenta de novo mais cedo.
    await sleep(point ? LOCATION_PUSH_MS : 3000);
  }
  locationRunning = false;
}

async function requestWakeLock() {
  try {
    if ("wakeLock" in navigator) wakeLock = await navigator.wakeLock.request("screen");
  } catch (_e) {
    /* best-effort — sem isto, o ecrã pode apagar-se e o browser pausa a localização */
  }
}
function releaseWakeLock() {
  try {
    wakeLock && wakeLock.release();
  } catch (_e) {
    /* noop */
  }
  wakeLock = null;
}
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && state.online) requestWakeLock();
});

// ── Rotas ────────────────────────────────────────────────────────────────────────────────
function startPolling() {
  if (pollTimer) clearTimeout(pollTimer);
  const tick = async () => {
    await refresh();
    if (state.session) pollTimer = setTimeout(tick, ROUTES_POLL_MS);
  };
  tick();
}

async function refresh() {
  // Enquanto a conta não está ativa, confirma a cada poll se já ficou (ex.: ao voltar da Stripe).
  if (state.session && !isActive(state.session)) await refreshProfile();
  const gid = state.session && state.session.gid;
  if (!gid) return; // sem sessão, ou o perfil acabou de a terminar (401)
  try {
    const routes = await Api.routes(gid);
    if (state.session && state.session.gid === gid) {
      state.routes = routes;
      render();
    }
  } catch (error) {
    onBackgroundFailure(error);
  }
}

function openRoute(gid) {
  state.openRouteGid = gid;
  render();
}

function getOpenRoute() {
  return state.routes.find((r) => r.route_gid === state.openRouteGid) || null;
}

function routeIsOffer(route) {
  return route.status === RouteStatus.OFFERED;
}
function activeStops(route) {
  return (route.stops || []).filter((s) => !isCancelled(s));
}
function allPickedUp(route) {
  const stops = activeStops(route);
  return stops.length > 0 && stops.every((s) => isPickedUp(s));
}
function isCancelled(stop) {
  return (stop.status || "").toLowerCase() === "cancelado";
}
function isArrived(stop) {
  return !!stop.arrived_at;
}
function isPickedUp(stop) {
  return !!stop.picked_up_at;
}

async function action(block, successMessage) {
  const gid = state.session && state.session.gid;
  if (!gid || state.busy) return;
  state.busy = true;
  render();
  try {
    await block(gid);
    if (successMessage) showToast(successMessage);
  } catch (error) {
    if (!endSessionIfRejected(error)) showToast(error.message || "Não foi possível concluir a ação.");
  }
  await refresh();
  state.busy = false;
  render();
}

function acceptRoute(route) {
  return action(async (gid) => {
    await Api.acceptRoute(gid, route.route_gid);
    state.openRouteGid = route.route_gid;
  }, "Rota aceite.");
}
function rejectRoute(route) {
  return action((gid) => Api.rejectRoute(gid, route.route_gid), "Rota recusada.");
}
function markArrived(route, subOrderId) {
  return action((gid) => Api.arrivedAtStop(gid, route.route_gid, subOrderId));
}
function markPickedUp(route, subOrderId) {
  return action((gid) => Api.pickedUpStop(gid, route.route_gid, subOrderId));
}
function completeRoute(route, code) {
  return action(async (gid) => {
    await Api.completeRoute(gid, route.route_gid, code);
    state.openRouteGid = null;
  }, "Entrega concluída. Bom trabalho!");
}

// ── Toast ────────────────────────────────────────────────────────────────────────────────
let toastTimer = null;
function showToast(message) {
  const el = document.getElementById("toast");
  el.textContent = message;
  el.classList.add("visible");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("visible"), 4000);
}

// ── Arranque ─────────────────────────────────────────────────────────────────────────────
function init() {
  if (state.session) {
    Api.setAccessToken(state.session.token);
    startPolling();
  } else if (safeGet(KEY_GID)) {
    // Sessão de uma versão anterior da app, sem token de acesso: tem de entrar de novo.
    state.authError = "Por segurança, entre de novo na sua conta.";
  }
  render();
}

document.addEventListener("DOMContentLoaded", init);
