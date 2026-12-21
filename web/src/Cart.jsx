import { api, rupees } from "./api.js";

/**
 * The live cart.
 *
 * It is refreshed from the server after every tool result rather than mirrored
 * from what the model said it did. The cart in the database is the one that
 * will be charged, so that is the one the user should be looking at.
 */
export default function Cart({ cart, onChange }) {
  if (!cart) return null;

  const empty = !cart.lines?.length;
  const blockers = (cart.violations || []).filter((v) => v.severity === "block");
  const confirms = (cart.violations || []).filter((v) => v.severity === "confirm");

  async function remove(dishId) {
    await api.removeLine(dishId);
    onChange();
  }

  async function clear() {
    await api.clearCart();
    onChange();
  }

  return (
    <div className="card">
      <h3>Cart</h3>

      {empty ? (
        <div className="muted">Nothing yet. Ask Genie for something.</div>
      ) : (
        <>
          <div className="muted" style={{ marginBottom: 6 }}>
            {cart.restaurant_name}
          </div>

          {cart.lines.map((line) => (
            <div className="line" key={line.dish_id}>
              <span className="qty">{line.quantity}&times;</span>
              <span className="name">
                {line.name}
                <small>
                  {rupees(line.unit_price_inr)} each
                  {line.allergens?.length ? ` \u00b7 ${line.allergens.join(", ")}` : ""}
                </small>
              </span>
              <span className="amt">{rupees(line.line_total_inr)}</span>
              <button
                className="ghost"
                title="Remove"
                style={{ padding: "0 7px", border: "none", color: "var(--muted)" }}
                onClick={() => remove(line.dish_id)}
              >
                &times;
              </button>
            </div>
          ))}

          <div className="total">
            <span>
              Total
              <div className="muted" style={{ fontWeight: 400 }}>
                {cart.eta_minutes} min delivery
              </div>
            </span>
            <span className="big">{rupees(cart.total_inr)}</span>
          </div>

          {blockers.map((v, i) => (
            <div className="blocked-banner" key={i} style={{ marginTop: 10 }}>
              <b>{v.code}</b>
              <div>{v.message}</div>
            </div>
          ))}

          {confirms.map((v, i) => (
            <div className="pill" key={i} style={{ marginTop: 10, display: "block" }}>
              Needs your confirmation: {v.message}
            </div>
          ))}

          <button className="ghost danger" style={{ marginTop: 12 }} onClick={clear}>
            Empty cart
          </button>
        </>
      )}
    </div>
  );
}
