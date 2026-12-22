import { useCallback, useEffect, useState } from "react";
import { api, getToken, setToken } from "./api.js";
import Auth from "./Auth.jsx";
import Cart from "./Cart.jsx";
import Chat from "./Chat.jsx";
import Orders from "./Orders.jsx";
import Security from "./Security.jsx";

export default function App() {
  const [user, setUser] = useState(null);
  const [mcpToken, setMcpToken] = useState("");
  const [cart, setCart] = useState(null);
  const [orders, setOrders] = useState([]);
  const [booting, setBooting] = useState(true);
  const [showSecurity, setShowSecurity] = useState(false);
  const [copied, setCopied] = useState(false);

  // Light is the default; the choice is remembered. Read once on mount rather
  // than held in a context -- one boolean used in one place does not need one.
  const [theme, setTheme] = useState(
    () => localStorage.getItem("twiggy.theme") || "light"
  );

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem("twiggy.theme", theme);
  }, [theme]);

  // Server state the chat can change. Pulled fresh after every tool result
  // rather than patched locally, so what is on screen is what is in the
  // database.
  const refresh = useCallback(async () => {
    try {
      const [cartData, orderData] = await Promise.all([api.cart(), api.orders()]);
      setCart(cartData);
      setOrders(orderData.orders || orderData || []);
    } catch {
      /* a failed refresh should not blank the screen mid-conversation */
    }
  }, []);

  useEffect(() => {
    if (!getToken()) {
      setBooting(false);
      return;
    }
    api
      .me()
      .then((me) => {
        setUser(me);
        return refresh();
      })
      .catch(() => setToken("")) // an expired token should not trap the user
      .finally(() => setBooting(false));
  }, [refresh]);

  function signOut() {
    setToken("");
    setUser(null);
    setCart(null);
    setOrders([]);
    setMcpToken("");
  }

  async function revealMcpToken() {
    const result = await api.mcpToken();
    setMcpToken(result.mcp_token || result.token || "");
  }

  if (booting) {
    return (
      <div className="center-screen">
        <div className="muted">Loading{"\u2026"}</div>
      </div>
    );
  }

  if (!user) {
    return (
      <Auth
        onAuthed={(me, token) => {
          setUser(me);
          if (token) setMcpToken(token);
          refresh();
        }}
      />
    );
  }

  const mcpUrl = `${window.location.origin}/mcp`;

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          Twiggy <span>Genie</span>
          <small>guardrails in code</small>
        </div>
        <div className="spacer" />
        <button className="ghost" onClick={() => setShowSecurity(true)}>
          Injection log
        </button>
        <button
          className="ghost"
          title={theme === "light" ? "Switch to dark" : "Switch to light"}
          aria-label={theme === "light" ? "Switch to dark" : "Switch to light"}
          onClick={() => setTheme(theme === "light" ? "dark" : "light")}
        >
          {theme === "light" ? "\u25D1 Dark" : "\u25D0 Light"}
        </button>
        <span className="who-chip">{user.display_name || user.email}</span>
        <button className="ghost" onClick={signOut}>
          Sign out
        </button>
      </header>

      <div className="columns">
        <aside className="col left">
          <div className="card">
            <h3>Your profile</h3>
            <div>
              <span className="pill accent">{user.diet}</span>
              {user.city && <span className="pill">{user.city}</span>}
              {user.default_budget && (
                <span className="pill">budget {"\u20b9"}{user.default_budget}</span>
              )}
            </div>
            <div className="muted" style={{ marginTop: 8, fontSize: 12 }}>
              Avoiding
            </div>
            <div>
              {user.allergens?.length ? (
                user.allergens.map((a) => (
                  <span className="pill bad" key={a}>
                    {a.replace("_", " ")}
                  </span>
                ))
              ) : (
                <span className="muted">nothing declared</span>
              )}
            </div>
            <p className="muted" style={{ fontSize: 12, marginBottom: 0 }}>
              Checked by the server on every cart change and again when the order is
              placed. The model cannot waive them.
            </p>
          </div>

          <div className="card">
            <h3>Connect an MCP client</h3>
            <div className="muted" style={{ fontSize: 12 }}>
              Endpoint
            </div>
            <code className="inline">{mcpUrl}</code>

            <div className="muted" style={{ fontSize: 12, marginTop: 10 }}>
              Bearer token
            </div>
            {mcpToken ? (
              <>
                <code className="inline">{mcpToken}</code>
                <button
                  className="ghost"
                  style={{ marginTop: 8 }}
                  onClick={() => {
                    navigator.clipboard?.writeText(mcpToken);
                    setCopied(true);
                    setTimeout(() => setCopied(false), 1500);
                  }}
                >
                  {copied ? "Copied" : "Copy token"}
                </button>
              </>
            ) : (
              <button className="ghost" style={{ marginTop: 6 }} onClick={revealMcpToken}>
                Issue a token
              </button>
            )}
            <p className="muted" style={{ fontSize: 11.5, marginBottom: 0 }}>
              Issuing a new token revokes the previous one. Only its hash is stored.
            </p>
          </div>
        </aside>

        <main className="col center">
          <Chat profile={user} onStateChange={refresh} />
        </main>

        <aside className="col right">
          <Cart cart={cart} onChange={refresh} />
          <Orders orders={orders} onChange={refresh} />
        </aside>
      </div>

      {showSecurity && <Security onClose={() => setShowSecurity(false)} />}
    </div>
  );
}
