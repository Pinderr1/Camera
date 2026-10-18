// Client for the hub's app API (/api/v1/app). Every request after pairing carries
// the device token; a 401 means this phone was revoked (or never paired).

import type { SyncPage } from "./logic/feed";

export class Unauthorized extends Error {}

export type Credentials = { hubUrl: string; token: string; deviceId: string };

export class HubClient {
  constructor(public creds: Credentials) {}

  get headers(): Record<string, string> {
    return { Authorization: `Bearer ${this.creds.token}`, "Content-Type": "application/json" };
  }

  url(path: string): string {
    return this.creds.hubUrl.replace(/\/$/, "") + path;
  }

  async request<T = any>(method: string, path: string, body?: unknown, timeoutMs = 15_000, signal?: AbortSignal): Promise<T> {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    signal?.addEventListener("abort", () => controller.abort());
    try {
      const response = await fetch(this.url(path), {
        method, headers: this.headers, body: body === undefined ? undefined : JSON.stringify(body), signal: controller.signal,
      });
      if (response.status === 401) throw new Unauthorized("This phone is no longer paired with Sentinel.");
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || `Sentinel answered ${response.status}`);
      return data as T;
    } finally {
      clearTimeout(timer);
    }
  }

  static async pair(hubUrl: string, code: string, name: string, platform: string): Promise<Credentials> {
    const response = await fetch(hubUrl.replace(/\/$/, "") + "/api/v1/app/pair", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code, name, platform }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || `Pairing failed (${response.status})`);
    return { hubUrl, token: data.token, deviceId: data.device_id };
  }

  sync(after: number, waitS: number, signal?: AbortSignal): Promise<SyncPage> {
    return this.request("GET", `/api/v1/app/sync?after=${after}&wait=${waitS}`, undefined, (waitS + 10) * 1000, signal);
  }

  home = () => this.request("GET", "/api/v1/app/home");
  me = () => this.request("GET", "/api/v1/app/me");
  chatHistory = () => this.request<any[]>("GET", "/api/v1/app/chat?limit=200");
  // An AI answer can take a few tool rounds; the hub gives up on the AI after its own deadline and answers locally.
  chat = (text: string) => this.request("POST", "/api/v1/app/chat", { text }, 60_000);
  ai = () => this.request("GET", "/api/v1/app/ai");
  notes = () => this.request<any[]>("GET", "/api/v1/app/notes");
  deleteNote = (id: string) => this.request("DELETE", `/api/v1/app/notes/${id}`);
  confirmProposal = (id: string, decision: "confirm" | "cancel") => this.request("POST", `/api/v1/app/proposals/${id}/${decision}`);
  answer = (questionId: string, replyId: string) => this.request("POST", `/api/v1/app/questions/${questionId}/answer`, { reply_id: replyId });
  incidents = () => this.request<any[]>("GET", "/api/v1/app/incidents?limit=50");
  incident = (id: string) => this.request("GET", `/api/v1/app/incidents/${id}`);
  incidentAction = (id: string, action: string) => this.request("POST", `/api/v1/app/incidents/${id}/actions`, { action });
  cameras = () => this.request<any[]>("GET", "/api/v1/app/cameras");
  settings = () => this.request("GET", "/api/v1/app/settings");
  saveSettings = (changes: Record<string, unknown>) => this.request("PUT", "/api/v1/app/settings", changes);
  saveVoice = (voice: Record<string, unknown>) => this.request("PUT", "/api/v1/app/me/voice", voice);
  setPushToken = (pushToken: string) => this.request("PUT", "/api/v1/app/me/push-token", { push_token: pushToken });
  memory = () => this.request("GET", "/api/v1/app/memory");
  forget = (layer: string) => this.request("DELETE", `/api/v1/app/memory/${layer}`);
  cancelVisit = (id: string) => this.request("DELETE", `/api/v1/app/expected-visits/${id}`);
  cancelWatch = (id: string) => this.request("DELETE", `/api/v1/app/watches/${id}`);
  deleteWeekly = (id: string) => this.request("DELETE", `/api/v1/app/weekly-visits/${id}`);
  unpair = () => this.request("DELETE", "/api/v1/app/me");

  /** Pictures need the token too: React Native's Image accepts headers on both platforms. */
  imageSource(path: string) {
    return { uri: this.url(path) + (path.includes("?") ? "&" : "?") + `t=${Date.now()}`, headers: { Authorization: `Bearer ${this.creds.token}` } };
  }
}
