// Action validation shared by Guide components (kept out of component files for fast refresh).
// Approved actions only (API §8.3): a known `type`, and for navigation a server-resolved
// RELATIVE href from the destination registry — or, for a plain `navigate`, an
// `external_allowlisted` destination: https on a host in EXTERNAL_HOSTS (the same list the
// server enforces in guide/registry.py). Anything else is not rendered — never executed — so
// a malformed or unexpected action cannot become a link.
const KNOWN = new Set([
  "navigate", "start_support_flow", "start_lead_flow", "handoff", "sign_in", "open_help",
  "open_status", "__local",
]);

// The public ZoikoStream site, home of the official Terms of Service.
const EXTERNAL_HOSTS = new Set(["zoikostream.com"]);

export const isKnownActionType = (type) => KNOWN.has(type);

export const isSafeHref = (href) =>
  typeof href === "string" && href.startsWith("/") && !href.startsWith("//") && !href.includes("\\");

export function isAllowedExternalHref(href) {
  if (typeof href !== "string") return false;
  try {
    const u = new URL(href);
    return u.protocol === "https:" && !u.username && !u.password && !u.port && EXTERNAL_HOSTS.has(u.hostname);
  } catch {
    return false;
  }
}

// An external destination opens in a new tab (as the Guide's external sources do, WF UX-015),
// so it never ends the conversation; relative ones keep using in-app navigation.
export const isExternalAction = (action) =>
  action?.type === "navigate" && isAllowedExternalHref(action.href);

export function renderable(action) {
  if (!action || !KNOWN.has(action.type) || typeof action.label !== "string") return false;
  if (isExternalAction(action)) return true;
  if (action.href !== undefined && !isSafeHref(action.href)) return false;
  const inGuide = ["start_support_flow", "start_lead_flow", "__local"].includes(action.type)
    || (action.type === "handoff" && action.target === "organizer");
  return inGuide || isSafeHref(action.href);
}

