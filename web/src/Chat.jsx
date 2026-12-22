import { useEffect, useRef, useState } from "react";
import { api, streamChat } from "./api.js";
import Markdown from "./Markdown.jsx";
import ToolTrace from "./ToolTrace.jsx";

/**
 * The conversation.
 *
 * Each assistant turn keeps its own tool-call list, so the trace stays
 * attached to the message it explains instead of scrolling away into a global
 * log. Turns are held in component state and sent back with the next request:
 * the server stores no session, so the transcript the user is looking at *is*
 * the conversation history.
 */
export default function Chat({ onStateChange, profile }) {
  const [turns, setTurns] = useState([]);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [suggestions, setSuggestions] = useState([]);
  const endRef = useRef(null);
  const abortRef = useRef(null);

  useEffect(() => {
    api
      .suggestions()
      .then((data) => setSuggestions(data.suggestions || []))
      .catch(() => setSuggestions([]));
  }, [profile?.id]);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [turns, busy]);

  async function send(text) {
    const message = (text ?? draft).trim();
    if (!message || busy) return;

    setDraft("");
    setError("");
    setBusy(true);

    // Only prose goes back as history. Tool results are server-side facts that
    // the next turn will re-read from the database anyway, and replaying them
    // as conversation would let a stale cart snapshot masquerade as current.
    const history = turns
      .filter((t) => t.content)
      .map((t) => ({ role: t.role, content: t.content }));

    const userTurn = { role: "user", content: message };
    const assistantTurn = { role: "assistant", content: "", calls: [], done: null };
    setTurns((prev) => [...prev, userTurn, assistantTurn]);

    const controller = new AbortController();
    abortRef.current = controller;

    const patchAssistant = (patch) =>
      setTurns((prev) => {
        const next = [...prev];
        const last = next.length - 1;
        next[last] = { ...next[last], ...patch(next[last]) };
        return next;
      });

    try {
      await streamChat({
        message,
        history,
        signal: controller.signal,
        onEvent: (name, data) => {
          if (name === "tool_call") {
            patchAssistant((t) => ({
              calls: [...t.calls, { name: data.name, arguments: data.arguments }],
            }));
          } else if (name === "tool_result") {
            patchAssistant((t) => {
              const calls = [...t.calls];
              // Match the most recent unresolved call of this name: tool calls
              // come back in order, so the first open one is always the right
              // target even when the same tool runs twice in a turn.
              for (let i = calls.length - 1; i >= 0; i -= 1) {
                if (calls[i].name === data.name && !calls[i].result) {
                  calls[i] = {
                    ...calls[i],
                    result: data.result,
                    duration_ms: data.duration_ms,
                  };
                  break;
                }
              }
              return { calls };
            });
            onStateChange?.();
          } else if (name === "text_delta") {
            // Appended, not replaced: this is the stream arriving.
            patchAssistant((t) => ({ content: t.content + data.content }));
          } else if (name === "text_reset") {
            // The model narrated before calling a tool. That text has served
            // its purpose; the real reply replaces it rather than stacking
            // underneath it.
            patchAssistant(() => ({ content: "" }));
          } else if (name === "text") {
            patchAssistant(() => ({ content: data.content }));
          } else if (name === "done") {
            patchAssistant(() => ({ done: data }));
            onStateChange?.();
          } else if (name === "error") {
            setError(data.message || "Something went wrong.");
          }
        },
      });
    } catch (err) {
      if (err.name !== "AbortError") setError(err.message);
    } finally {
      setBusy(false);
      abortRef.current = null;
    }
  }

  return (
    <>
      <div className="messages">
        {turns.length === 0 && (
          <div className="empty-state">
            <h2>What are you hungry for?</h2>
            <p>
              Ask in plain language. Genie searches the catalogue, builds a cart and asks
              before it orders — and every tool call it makes is shown with the reply,
              so you can see exactly what happened and why.
            </p>
          </div>
        )}

        {turns.map((turn, i) =>
          turn.role === "user" ? (
            <div className="msg user" key={i}>
              <div className="who">You</div>
              <div className="body">{turn.content}</div>
            </div>
          ) : (
            <div className="msg" key={i}>
              <div className="who">
                Genie
                {turn.done?.asked_clarifying_question && (
                  <span className="pill accent" style={{ marginLeft: 8 }}>
                    asked a question
                  </span>
                )}
              </div>
              <ToolTrace calls={turn.calls} />
              <div className="body" aria-live="polite">
                {turn.content ? (
                  <Markdown text={turn.content} />
                ) : busy && i === turns.length - 1 ? (
                  <span className="thinking">
                    Thinking<i />
                    <i />
                    <i />
                  </span>
                ) : null}
              </div>
              {turn.done && (
                <div className="turn-meta">
                  {turn.done.tool_calls} tool call
                  {turn.done.tool_calls === 1 ? "" : "s"} &middot; {turn.done.latency_ms} ms
                  &middot; {turn.done.usage?.total_tokens ?? 0} tokens &middot; ~$
                  {(turn.done.usage?.estimated_cost_usd ?? 0).toFixed(5)} (estimated)
                  &middot; {turn.done.model}
                </div>
              )}
            </div>
          )
        )}

        {error && (
          <div className="msg">
            <div className="error">{error}</div>
          </div>
        )}
        <div ref={endRef} />
      </div>

      <div className="composer">
        {turns.length === 0 && suggestions.length > 0 && (
          <div className="suggestions">
            {suggestions.map((s) => (
              <button key={s} onClick={() => send(s)} disabled={busy}>
                {s}
              </button>
            ))}
          </div>
        )}
        <form
          onSubmit={(e) => {
            e.preventDefault();
            send();
          }}
        >
          <input
            value={draft}
            placeholder={"Order something light and under 300\u2026"}
            onChange={(e) => setDraft(e.target.value)}
            disabled={busy}
            autoFocus
          />
          <button className="primary" disabled={busy || !draft.trim()}>
            Send
          </button>
          {busy && (
            <button type="button" className="ghost" onClick={() => abortRef.current?.abort()}>
              Stop
            </button>
          )}
        </form>
      </div>
    </>
  );
}
