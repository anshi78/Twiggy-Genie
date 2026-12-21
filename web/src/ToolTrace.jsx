import { useState } from "react";

/**
 * One tool call, rendered as it happens.
 *
 * This is the part of the UI that makes the guardrails checkable. When Genie
 * says it cannot add a dish, the trace shows `add_to_cart` returning
 * `ok: false` with a violation code from the policy kernel. Without it, a user
 * -- or a judge -- has no way to tell a server-side refusal from the model
 * simply being agreeable, and those two things deserve very different trust.
 */
function statusOf(call) {
  if (!call.result) return "running";
  if (call.result.ok === false) return "refused";
  return "ok";
}

function TraceRow({ call }) {
  const [open, setOpen] = useState(false);
  const state = statusOf(call);
  const args = Object.entries(call.arguments || {})
    .filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => `${k}=${JSON.stringify(v)}`)
    .join(" ");

  return (
    <div className="trace">
      <div className="trace-head" onClick={() => setOpen(!open)}>
        <span className={`dot ${state}`} />
        <span className="name">{call.name}</span>
        <span style={{ color: "var(--muted)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
          {args}
        </span>
        {state === "refused" && <span className="pill bad">refused</span>}
        {call.duration_ms != null && <span className="ms">{call.duration_ms} ms</span>}
      </div>
      {open && call.result && (
        <pre>{JSON.stringify(call.result, null, 2)}</pre>
      )}
    </div>
  );
}

export default function ToolTrace({ calls }) {
  if (!calls?.length) return null;

  // Any refusal carrying a policy code is worth stating in prose above the
  // trace, because that is the thing a user most needs to understand and the
  // least likely thing they will expand a JSON panel to find.
  const blocked = calls
    .filter((c) => c.result?.ok === false && c.result?.violations?.length)
    .flatMap((c) => c.result.violations);

  return (
    <div>
      {blocked.length > 0 && (
        <div className="blocked-banner">
          <b>Blocked by policy</b>
          {blocked.map((v, i) => (
            <div key={i}>
              <code className="inline">{v.code}</code> {v.message}
            </div>
          ))}
        </div>
      )}
      {calls.map((call, i) => (
        <TraceRow key={`${call.name}-${i}`} call={call} />
      ))}
    </div>
  );
}
