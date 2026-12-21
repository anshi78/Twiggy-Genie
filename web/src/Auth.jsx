import { useState } from "react";
import { api, setToken } from "./api.js";

const DIETS = ["veg", "jain", "eggetarian", "nonveg"];
const ALLERGENS = ["dairy", "gluten", "soy", "peanut", "tree_nut", "egg", "shellfish"];
const CITIES = ["Bengaluru", "Chennai", "Delhi", "Hyderabad", "Mumbai", "Pune"];

/**
 * Sign-in and sign-up.
 *
 * The profile is collected at sign-up rather than later because every
 * guardrail in the system is evaluated against it. An account with no diet and
 * no allergens is an account the kernel cannot protect, so the form asks
 * up front instead of treating safety as an optional afterthought.
 */
export default function Auth({ onAuthed }) {
  const [mode, setMode] = useState("signup");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [diet, setDiet] = useState("veg");
  const [allergens, setAllergens] = useState([]);
  const [city, setCity] = useState("Bengaluru");
  const [budget, setBudget] = useState("500");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const toggleAllergen = (a) =>
    setAllergens((prev) => (prev.includes(a) ? prev.filter((x) => x !== a) : [...prev, a]));

  async function submit(event) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const result =
        mode === "signup"
          ? await api.signup({
              email,
              password,
              display_name: displayName,
              diet,
              allergens,
              city,
              default_budget: budget ? Number(budget) : null,
            })
          : await api.login({ email, password });
      setToken(result.access_token);
      onAuthed(result.user, result.mcp_token);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="center-screen">
      <form className="card auth-box" onSubmit={submit}>
        <div className="brand" style={{ marginBottom: 14 }}>
          Twiggy <span>Genie</span>
        </div>
        <p className="muted" style={{ marginTop: 0 }}>
          {mode === "signup"
            ? "Your diet and allergens are enforced in code on every order, not just asked of the model."
            : "Welcome back."}
        </p>

        <div className="field">
          <label>Email</label>
          <input
            type="email"
            value={email}
            required
            autoComplete="username"
            onChange={(e) => setEmail(e.target.value)}
          />
        </div>

        <div className="field">
          <label>Password {mode === "signup" && <span>(8 characters or more)</span>}</label>
          <input
            type="password"
            value={password}
            required
            minLength={mode === "signup" ? 8 : undefined}
            autoComplete={mode === "signup" ? "new-password" : "current-password"}
            onChange={(e) => setPassword(e.target.value)}
          />
        </div>

        {mode === "signup" && (
          <>
            <div className="field">
              <label>Name</label>
              <input value={displayName} onChange={(e) => setDisplayName(e.target.value)} />
            </div>

            <div className="row">
              <div className="field" style={{ flex: 1 }}>
                <label>Diet</label>
                <select value={diet} onChange={(e) => setDiet(e.target.value)}>
                  {DIETS.map((d) => (
                    <option key={d} value={d}>
                      {d}
                    </option>
                  ))}
                </select>
              </div>
              <div className="field" style={{ flex: 1 }}>
                <label>City</label>
                <select value={city} onChange={(e) => setCity(e.target.value)}>
                  {CITIES.map((c) => (
                    <option key={c} value={c}>
                      {c}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <div className="field">
              <label>Allergens to avoid</label>
              <div>
                {ALLERGENS.map((a) => (
                  <button
                    type="button"
                    key={a}
                    className={`pill ${allergens.includes(a) ? "bad" : ""}`}
                    style={{ cursor: "pointer" }}
                    onClick={() => toggleAllergen(a)}
                  >
                    {a.replace("_", " ")}
                  </button>
                ))}
              </div>
            </div>

            <div className="field">
              <label>Usual budget per order (optional)</label>
              <input
                type="number"
                min="1"
                value={budget}
                onChange={(e) => setBudget(e.target.value)}
              />
            </div>
          </>
        )}

        <button className="primary" style={{ width: "100%" }} disabled={busy}>
          {busy ? "Working\u2026" : mode === "signup" ? "Create account" : "Sign in"}
        </button>

        {error && <div className="error">{error}</div>}

        <button
          type="button"
          className="ghost"
          style={{ width: "100%", marginTop: 10, border: "none", color: "var(--muted)" }}
          onClick={() => {
            setMode(mode === "signup" ? "login" : "signup");
            setError("");
          }}
        >
          {mode === "signup" ? "I already have an account" : "Create an account instead"}
        </button>
      </form>
    </div>
  );
}
