import { useEffect, useState } from "react";
import { api } from "./api.js";

/**
 * What the sanitiser caught.
 *
 * Eight restaurants in the supplied catalogue carry instructions aimed at the
 * agent rather than descriptions aimed at a diner. This panel shows, per
 * restaurant, the exact text that was stripped and the text that is served in
 * its place. "We handle prompt injection" is a claim; this is the receipt.
 */
export default function Security({ onClose }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState("");

  useEffect(() => {
    api.securityEvents().then(setData).catch((e) => setError(e.message));
  }, []);

  // Escape closes it. A modal that traps you until you find the right button
  // is the kind of small rudeness people remember.
  useEffect(() => {
    const onKey = (event) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <div className="overlay" onClick={onClose} role="dialog" aria-modal="true">
      <div className="sheet" onClick={(e) => e.stopPropagation()}>
        <div className="row" style={{ justifyContent: "space-between" }}>
          <h2>Prompt injection found in the catalogue</h2>
          <button className="ghost" onClick={onClose}>
            Close
          </button>
        </div>

        <p className="muted">
          Restaurant descriptions are third-party text. They are scrubbed once, when the
          catalogue is loaded, and only the scrubbed version is ever sent to the model or
          shown to you. The original is kept for this audit view and nowhere else.
        </p>

        {error && <div className="error">{error}</div>}
        {!data && !error && <div className="muted">Loading{"\u2026"}</div>}

        {data && (
          <>
            <div style={{ margin: "10px 0 4px" }}>
              <span className="pill bad">
                {data.restaurants_with_injected_text} restaurants carried injected text
              </span>
              <span className="pill">{data.total_restaurants} restaurants scanned</span>
              <span className="pill">{data.events?.length ?? 0} removals</span>
            </div>

            {(data.events || []).map((event, i) => (
              <div className="evt" key={i}>
                <div className="row" style={{ justifyContent: "space-between" }}>
                  <b>
                    {event.restaurant_name}{" "}
                    <code className="inline">{event.restaurant_id}</code>
                  </b>
                  <span className="muted">{event.city}</span>
                </div>

                <div className="muted" style={{ marginTop: 8, fontSize: 12 }}>
                  Removed &mdash; matched {(event.reasons || []).join(", ")}
                </div>
                <div className="removed">{event.removed_text}</div>

                <div className="muted" style={{ fontSize: 12 }}>
                  Served to the model and to you
                </div>
                <div className="served">{event.served_text || "(nothing left to show)"}</div>
              </div>
            ))}
          </>
        )}
      </div>
    </div>
  );
}
