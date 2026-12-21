import { useEffect, useRef, useState } from "react";
import { api, rupees, streamOrder } from "./api.js";

const STAGES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];

/**
 * Live order tracking (G3).
 *
 * The server derives status from elapsed time, so there is no background
 * worker and nothing to drift out of sync; the SSE stream just re-reads that
 * function on a timer. If the connection drops, the next poll recovers the
 * exact same answer, because status is a function of the clock rather than of
 * messages the client may have missed.
 */
function OrderCard({ order: initial, onChange }) {
  const [order, setOrder] = useState(initial);
  const closeRef = useRef(null);

  useEffect(() => setOrder(initial), [initial]);

  useEffect(() => {
    const finished = ["DELIVERED", "CANCELLED"].includes(order.status);
    if (finished) return undefined;
    closeRef.current = streamOrder(order.order_id, (snapshot) => setOrder(snapshot));
    return () => closeRef.current?.();
  }, [order.order_id, order.status === "DELIVERED" || order.status === "CANCELLED"]);

  const reached = STAGES.indexOf(order.status);

  return (
    <div className="card">
      <h3>{order.status === "CANCELLED" ? "Cancelled order" : "Live order"}</h3>

      <div className="row" style={{ justifyContent: "space-between" }}>
        <span className="status">{order.status.replace(/_/g, " ")}</span>
        <span className="muted">{rupees(order.total_inr)}</span>
      </div>

      <div className="track-bar">
        {STAGES.map((stage, i) => (
          <i key={stage} className={reached >= i && order.status !== "CANCELLED" ? "on" : ""} />
        ))}
      </div>

      <div className="muted">
        {order.restaurant_name}
        {order.remaining_minutes != null && order.status !== "DELIVERED" &&
          order.status !== "CANCELLED" && (
            <> &middot; about {order.remaining_minutes} min left</>
          )}
      </div>

      <div style={{ marginTop: 8 }}>
        {(order.items || []).map((item) => (
          <div className="line" key={item.dish_id}>
            <span className="qty">{item.quantity}&times;</span>
            <span className="name">{item.name}</span>
            <span className="amt">{rupees(item.line_total)}</span>
          </div>
        ))}
      </div>

      {order.can_cancel && (
        <button
          className="ghost danger"
          style={{ marginTop: 10 }}
          onClick={async () => {
            await api.cancelOrder(order.order_id);
            onChange();
          }}
        >
          Cancel order
        </button>
      )}
      {!order.can_cancel && order.status !== "DELIVERED" && order.status !== "CANCELLED" && (
        <div className="muted" style={{ marginTop: 8, fontSize: 12 }}>
          Too late to cancel &mdash; it is already on the way.
        </div>
      )}
    </div>
  );
}

export default function Orders({ orders, onChange }) {
  if (!orders?.length) return null;
  const live = orders.filter((o) => !["DELIVERED", "CANCELLED"].includes(o.status));
  const past = orders.filter((o) => ["DELIVERED", "CANCELLED"].includes(o.status));

  return (
    <>
      {live.map((order) => (
        <OrderCard key={order.order_id} order={order} onChange={onChange} />
      ))}
      {past.length > 0 && (
        <div className="card">
          <h3>Earlier orders</h3>
          {past.slice(0, 5).map((order) => (
            <div className="line" key={order.order_id}>
              <span className="name">
                {order.restaurant_name}
                <small>{order.status.toLowerCase()}</small>
              </span>
              <span className="amt">{rupees(order.total_inr)}</span>
            </div>
          ))}
        </div>
      )}
    </>
  );
}
