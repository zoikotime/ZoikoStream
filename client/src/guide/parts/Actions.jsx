import { useEffect } from "react";
import { isExternalAction, isKnownActionType, renderable } from "./actionUtils";
import { track } from "../guideAnalytics";

// A real link for an allowlisted external destination (the official Terms of Service): the
// browser opens it in a new tab, so the conversation stays put. onAction still runs, for the
// click telemetry only — it navigates relative hrefs alone. Everything else stays a button.
function ActionControl({ action, className, onAction, children }) {
  if (isExternalAction(action)) {
    return (
      <a className={className} href={action.href} target="_blank" rel="noopener noreferrer" onClick={() => onAction(action)}>
        {children}
        <span className="zg-sr"> (opens in a new tab)</span>
      </a>
    );
  }
  return (
    <button type="button" className={className} onClick={() => onAction(action)}>
      {children}
    </button>
  );
}

// Unknown action types are never rendered or executed (API §8.3); each distinct one is
// recorded once as telemetry so a server/client vocabulary drift is visible (type only).
const reported = new Set();
function reportUnknown(actions) {
  for (const a of actions || []) {
    if (!a || isKnownActionType(a.type)) continue;
    const type = typeof a.type === "string" ? a.type : "invalid";
    const key = `${a.action_id || ""}:${type}`;
    if (reported.has(key)) continue;
    reported.add(key);
    track("unknown_action", { action_type: type, cta_id: a.action_id });
  }
}

export default function Actions({ actions = [], onAction, max = 2 }) {
  useEffect(() => reportUnknown(actions), [actions]);
  const list = (actions || []).filter(renderable);
  if (!list.length) return null;
  // At most two prominent actions; extras become tertiary links (Prompt §15, Figma §5.1).
  const prominent = list.slice(0, max);
  const extra = list.slice(max);
  return (
    <div>
      <div className="zg-actions">
        {prominent.map((a, i) => (
          <ActionControl
            key={`${a.action_id}-${i}`}
            action={a}
            className={`zg-btn ${i === 0 ? "zg-btn--primary" : "zg-btn--secondary"}`}
            onAction={onAction}
          >
            {a.label}
          </ActionControl>
        ))}
      </div>
      {extra.length > 0 && (
        <div className="zg-links">
          {extra.map((a, i) => (
            <ActionControl key={`${a.action_id}-x${i}`} action={a} className="zg-link" onAction={onAction}>
              {a.label}
            </ActionControl>
          ))}
        </div>
      )}
    </div>
  );
}
