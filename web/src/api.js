/**
 * The whole HTTP surface the UI touches, in one place.
 *
 * The session token lives in localStorage rather than a cookie. This is a
 * demo app served from the same origin as its API, so there is no CSRF
 * surface a cookie would protect against, and a bearer token in a header is
 * the same mechanism the MCP server uses -- one auth story instead of two.
 */

const TOKEN_KEY = "twiggy.token";

export function getToken() {
  return localStorage.getItem(TOKEN_KEY) || "";
}

export function setToken(token) {
  if (token) localStorage.setItem(TOKEN_KEY, token);
  else localStorage.removeItem(TOKEN_KEY);
}

function authHeaders(extra = {}) {
  const token = getToken();
  return token ? { ...extra, Authorization: `Bearer ${token}` } : extra;
}

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

async function request(path, { method = "GET", body } = {}) {
  const response = await fetch(path, {
    method,
    headers: authHeaders(body ? { "Content-Type": "application/json" } : {}),
    body: body ? JSON.stringify(body) : undefined,
  });

  if (response.status === 204) return null;

  const text = await response.text();
  let payload = null;
  try {
    payload = text ? JSON.parse(text) : null;
  } catch {
    payload = { detail: text };
  }

  if (!response.ok) {
    const detail = payload?.detail;
    // FastAPI validation errors arrive as a list of objects; flatten them so
    // the UI never renders "[object Object]" at a user.
    const message = Array.isArray(detail)
      ? detail.map((d) => d.msg || JSON.stringify(d)).join("; ")
      : detail || `Request failed (${response.status})`;
    throw new ApiError(message, response.status);
  }
  return payload;
}

export const api = {
  signup: (body) => request("/api/auth/signup", { method: "POST", body }),
  login: (body) => request("/api/auth/login", { method: "POST", body }),
  me: () => request("/api/auth/me"),
  updateMe: (body) => request("/api/auth/me", { method: "PATCH", body }),
  mcpToken: () => request("/api/auth/mcp-token", { method: "POST" }),

  cart: () => request("/api/cart"),
  clearCart: () => request("/api/cart/clear", { method: "POST" }),
  removeLine: (dishId) =>
    request(`/api/cart/items/${encodeURIComponent(dishId)}`, { method: "DELETE" }),

  orders: () => request("/api/orders"),
  order: (id) => request(`/api/orders/${encodeURIComponent(id)}`),
  cancelOrder: (id) =>
    request(`/api/orders/${encodeURIComponent(id)}/cancel`, { method: "POST" }),

  suggestions: () => request("/api/chat/suggestions"),
  securityEvents: () => request("/api/chat/security-events"),
  health: () => request("/api/health"),
};

/**
 * Stream a chat turn.
 *
 * `EventSource` cannot be used here because it only issues GET requests and
 * cannot set an Authorization header, so the SSE frames are parsed by hand off
 * a `fetch` body reader. `onEvent` is called once per frame as it arrives,
 * which is what makes the tool trace appear live rather than at the end.
 */
export async function streamChat({ message, history, onEvent, signal }) {
  const response = await fetch("/api/chat/stream", {
    method: "POST",
    headers: authHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ message, history }),
    signal,
  });

  if (!response.ok || !response.body) {
    const text = await response.text().catch(() => "");
    throw new ApiError(text || `Chat failed (${response.status})`, response.status);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    // SSE frames are separated by a blank line. A partial frame stays in the
    // buffer until the rest of it arrives.
    let split;
    while ((split = buffer.indexOf("\n\n")) !== -1) {
      const frame = buffer.slice(0, split);
      buffer = buffer.slice(split + 2);

      let eventName = "message";
      const dataLines = [];
      for (const line of frame.split("\n")) {
        if (line.startsWith("event:")) eventName = line.slice(6).trim();
        else if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
      }
      if (!dataLines.length) continue;
      try {
        onEvent(eventName, JSON.parse(dataLines.join("\n")));
      } catch {
        /* a malformed frame should not kill the stream */
      }
    }
  }
}

/**
 * Subscribe to live order status (G3).
 *
 * The token travels as a query parameter because `EventSource` cannot send
 * headers. That is a real trade-off: tokens in URLs can end up in server logs.
 * It is accepted here because the endpoint is read-only and the token is
 * per-user and revocable, and it is called out in ARCHITECTURE.md rather than
 * left for a reviewer to find.
 */
export function streamOrder(orderId, onUpdate) {
  const url = `/api/orders/${encodeURIComponent(orderId)}/stream?token=${encodeURIComponent(
    getToken()
  )}`;
  const source = new EventSource(url);

  // The server sends named events, so the default `onmessage` handler never
  // fires -- each name has to be subscribed to explicitly.
  const handle = (event) => {
    try {
      onUpdate(JSON.parse(event.data));
    } catch {
      /* ignore keep-alives and malformed frames */
    }
  };
  source.addEventListener("status", handle);
  source.addEventListener("done", (event) => {
    handle(event);
    source.close();
  });
  source.addEventListener("timeout", () => source.close());
  source.addEventListener("error", () => source.close());
  source.onerror = () => source.close();
  return () => source.close();
}

export const rupees = (n) => `\u20B9${Number(n || 0).toLocaleString("en-IN")}`;
