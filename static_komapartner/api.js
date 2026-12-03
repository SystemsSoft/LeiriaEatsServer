// Cliente das rotas do estafeta (/drivers/...) — mesma API do KomaPartner (app KMP),
// servidor: KomaServer/LeiriaEatsServer/api/routes/drivers.py.
//
// Como esta página é servida pelo próprio api.leiriaeats.com (em /komapartner/), os
// pedidos vão para caminhos absolutos ("/drivers/...") e caem na mesma origem — sem CORS.
//
// Em desenvolvimento local (fora desse domínio), defina window.KOMAPARTNER_API_BASE antes
// de app.js carregar (ex.: num <script> no index.html) para apontar a um servidor à parte —
// tem de estar nas CORS_ORIGINS desse servidor (core/config.py), ou o pedido falha no browser.
const API_BASE = (typeof window !== "undefined" && window.KOMAPARTNER_API_BASE) || "";

/** Únicas rotas do estafeta sem sessão — todas as outras levam o token (core/acesso.py). */
const PUBLIC_PATHS = new Set(["/drivers/login", "/drivers/register"]);

/** Erro devolvido pelo servidor; `message` é o `detail` da resposta quando o há. */
class ApiError extends Error {
  constructor(message, status = 0) {
    super(message);
    this.status = status;
  }
  /** 401: token em falta, expirado (30 dias) ou a senha mudou — a sessão já não vale. */
  get isSessionRejected() {
    return this.status === 401;
  }
  /** 403: o token é de outro estafeta. */
  get isForbidden() {
    return this.status === 403;
  }
}

let accessToken = null;

async function request(path, { method = "GET", body, query } = {}) {
  const url = new URL(API_BASE + path, window.location.origin);
  if (query) {
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined && value !== null) url.searchParams.set(key, value);
    }
  }
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (accessToken && !PUBLIC_PATHS.has(path)) headers["Authorization"] = `Bearer ${accessToken}`;

  let response;
  try {
    response = await fetch(url, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (_networkError) {
    throw new ApiError("Sem ligação ao servidor.", 0);
  }

  const text = await response.text();
  const data = text ? JSON.parse(text) : null;
  if (!response.ok) {
    const detail = data && typeof data === "object" ? data.detail : null;
    throw new ApiError(detail || `Erro ${response.status} ao comunicar com o servidor.`, response.status);
  }
  return data;
}

const Api = {
  /** Token da sessão atual (null sem sessão) — lido a cada pedido. */
  setAccessToken(token) {
    accessToken = token || null;
  },

  login(login, password) {
    return request("/drivers/login", { method: "POST", body: { login, password } });
  },

  register(payload) {
    return request("/drivers/register", { method: "POST", body: payload });
  },

  profile(gid) {
    return request(`/drivers/${encodeURIComponent(gid)}`);
  },

  /** Link da Stripe para o estafeta configurar onde recebe os pagamentos. */
  async paymentsOnboardingUrl(gid) {
    const result = await request(`/drivers/${encodeURIComponent(gid)}/stripe-onboarding`, { method: "POST" });
    return result.onboarding_url;
  },

  checkPaymentsOnboarding(gid) {
    return request(`/drivers/${encodeURIComponent(gid)}/stripe-onboarding/complete`, { method: "POST" });
  },

  routes(gid) {
    return request("/drivers/routes", { query: { driver_id: gid } });
  },

  acceptRoute(gid, routeGid) {
    return request(`/drivers/routes/${encodeURIComponent(routeGid)}/accept`, {
      method: "POST",
      query: { driver_id: gid },
    });
  },

  rejectRoute(gid, routeGid) {
    return request(`/drivers/routes/${encodeURIComponent(routeGid)}/reject`, {
      method: "POST",
      query: { driver_id: gid },
    });
  },

  arrivedAtStop(gid, routeGid, subOrderId) {
    return request(`/drivers/routes/${encodeURIComponent(routeGid)}/stops/${subOrderId}/arrived`, {
      method: "POST",
      query: { driver_id: gid },
    });
  },

  pickedUpStop(gid, routeGid, subOrderId) {
    return request(`/drivers/routes/${encodeURIComponent(routeGid)}/stops/${subOrderId}/picked-up`, {
      method: "POST",
      query: { driver_id: gid },
    });
  },

  /** `code` é o código que o cliente mostra no app Koma — o servidor valida-o. */
  completeRoute(gid, routeGid, code) {
    return request(`/drivers/routes/${encodeURIComponent(routeGid)}/complete`, {
      method: "POST",
      query: { driver_id: gid },
      body: { code },
    });
  },

  updateLocation(gid, latitude, longitude) {
    return request("/drivers/location", {
      method: "POST",
      query: { driver_id: gid },
      body: { latitude, longitude },
    });
  },
};
