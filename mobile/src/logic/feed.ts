// Pure logic for the Sentinel app (no React Native imports), so it is tested with
// `node --test` without installing anything (see feed.test.ts).

export type FeedItem = {
  seq: number;
  kind: string; // question | alert | incident | chat | coverage | watch | answered | system
  created_ms: number;
  dedupe_key: string;
  payload: Record<string, any>;
};

export type SyncPage = { items: FeedItem[]; last_seq: number; gap: boolean; head: number };

export type FeedState = { lastSeq: number; items: FeedItem[]; needsReload: boolean };

export const MAX_KEPT_ITEMS = 300;

/** Add a sync page to what the phone already has: ordered by seq, never duplicated,
 *  and `needsReload` when the hub says the phone missed items (gap). */
export function mergePage(state: FeedState, page: SyncPage): FeedState {
  const known = new Set(state.items.map((item) => item.seq));
  const fresh = page.items.filter((item) => !known.has(item.seq) && item.seq > 0);
  const items = [...state.items, ...fresh].sort((a, b) => a.seq - b.seq).slice(-MAX_KEPT_ITEMS);
  return { lastSeq: Math.max(page.last_seq, page.gap ? page.last_seq : state.lastSeq), items, needsReload: state.needsReload || page.gap };
}

/** Reconnection delay after `attempt` consecutive failures: 1 s, 2 s, 4 s ... capped at 60 s, with jitter. */
export function backoffMs(attempt: number, random: () => number = Math.random): number {
  const base = Math.min(60_000, 1000 * 2 ** Math.max(0, attempt));
  return Math.round(base * (0.8 + 0.4 * random()));
}

/** Items worth a notification on the phone while the app is open (push covers the rest). */
export function notifiable(item: FeedItem): boolean {
  return item.payload.notify !== false && (item.kind === "question" || item.kind === "alert" || item.kind === "watch" || item.kind === "system");
}

/** Cached coverage describes the last successful home response, never current
 *  monitoring while disconnected or after that response has gone stale. */
export function coverageView(home: any, connected: boolean, nowMs = Date.now()) {
  const confirmedAt = Number(home?._receivedAtMs || 0);
  const ageMs = nowMs - confirmedAt;
  const current = connected && confirmedAt > 0 && ageMs >= 0 && ageMs <= 45_000;
  const when = confirmedAt > 0 ? new Date(confirmedAt).toLocaleString() : "time unavailable";
  return {
    current,
    title: current ? "Now" : "Last confirmed status",
    note: current ? "" : `Last update: ${when}${confirmedAt > 0 ? ` · ${Math.max(0, Math.floor(ageMs / 60_000))} min ago` : ""}. Current monitoring cannot be verified.`,
  };
}

export type QuickAction =
  | { type: "answer"; questionId: string; replyId: string }
  | { type: "incident"; incidentId: string; action: string }
  | { type: "open"; screen: "cameras" | "incident"; incidentId?: string };

/** What a notification button does. Unknown buttons do nothing (never guess). */
export function quickAction(item: FeedItem, buttonId: string): QuickAction | null {
  const payload = item.payload || {};
  if (buttonId === "show_cameras") return { type: "open", screen: "cameras" };
  if (item.kind === "question") {
    const allowed = (payload.quick_replies || []).map((reply: any) => reply.id);
    return allowed.includes(buttonId) && payload.question_id ? { type: "answer", questionId: payload.question_id, replyId: buttonId } : null;
  }
  if (item.kind === "alert" && payload.incident_id) {
    if (buttonId === "investigate") return { type: "open", screen: "incident", incidentId: payload.incident_id };
    return (payload.actions || []).includes(buttonId) ? { type: "incident", incidentId: payload.incident_id, action: buttonId } : null;
  }
  return null;
}

const PRIVATE_V4 = [/^10\./, /^192\.168\./, /^172\.(1[6-9]|2\d|3[01])\./, /^127\./, /^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\./, /^169\.254\./];

/** Sentinel is never exposed to the internet: the hub address should be on the home network or a VPN
 *  (Tailscale/WireGuard addresses are 100.64.0.0/10 or a private name). Returns a warning, or "" when fine. */
export function hubAddressWarning(url: string): string {
  let parsed: URL;
  try {
    parsed = new URL(url);
  } catch {
    return "That isn't a valid address. Example: http://192.168.1.20:8080";
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return "Use an http:// or https:// address.";
  const host = parsed.hostname.replace(/^\[|\]$/g, "");
  const local = PRIVATE_V4.some((pattern) => pattern.test(host)) || host === "localhost" || host.endsWith(".local") || host.endsWith(".ts.net")
    || /^f[cd][0-9a-f]{2}:/i.test(host) || /^fe80:/i.test(host);
  if (!local) return "This looks like an internet address. Connect to Sentinel through your home network or a VPN, never through port forwarding.";
  return "";
}

export function clock(ms: number): string {
  const date = new Date(ms);
  return `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
}

/** The few words a notification shows when push content is "minimal" on the hub. */
export function itemTitle(item: FeedItem): string {
  const payload = item.payload || {};
  switch (item.kind) {
    case "question": return "Sentinel asks";
    case "alert": return `Alert (${payload.severity || ""})`.replace(" ()", "");
    case "watch": return "You asked me to let you know";
    case "system": return payload.title || "Sentinel";
    default: return "Sentinel";
  }
}
