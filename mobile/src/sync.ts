// Near-real-time updates without opening anything to the internet: the app asks the
// hub "anything after #N?" and the hub holds the request up to 25 s until there is.
// On errors it waits (1 s, 2 s, 4 s ... 60 s) and asks again from the last number it
// has, so nothing is missed or shown twice. Paused while the app is in the background
// (push notifications cover that time, when the owner turned push on at the hub).

import { AppState } from "react-native";

import { HubClient, Unauthorized } from "./api";
import { backoffMs, mergePage, type FeedItem, type FeedState } from "./logic/feed";
import { cacheGet, cacheSet } from "./storage";

export type SyncStatus = "connecting" | "live" | "offline" | "unpaired";

export class SyncLoop {
  private state: FeedState = { lastSeq: 0, items: [], needsReload: false };
  private running = false;
  private abort: AbortController | null = null;
  private appState: string | null | undefined = AppState.currentState; // null until React Native knows (RN 0.88 typing)
  private subscription: { remove: () => void } | null = null;

  constructor(
    private client: HubClient,
    private onItems: (fresh: FeedItem[], reload: boolean) => void,
    private onStatus: (status: SyncStatus) => void,
  ) {}

  async start(): Promise<void> {
    this.state = await cacheGet<FeedState>("feed", this.state);
    this.running = true;
    this.subscription = AppState.addEventListener("change", (next) => {
      this.appState = next;
      if (next === "active") this.abort?.abort(); // wake the loop at once when the owner opens the app
    });
    void this.loop();
  }

  stop(): void {
    this.running = false;
    this.abort?.abort();
    this.subscription?.remove();
  }

  private async loop(): Promise<void> {
    let failures = 0;
    let established = false;
    while (this.running) {
      if (this.appState !== "active") {
        await new Promise((resolve) => setTimeout(resolve, 2000));
        continue;
      }
      this.abort = new AbortController();
      try {
        if (failures || !established) this.onStatus("connecting");
        const page = await this.client.sync(this.state.lastSeq, 25, this.abort.signal);
        const before = new Set(this.state.items.map((item) => item.seq));
        this.state = mergePage(this.state, page);
        const fresh = this.state.items.filter((item) => !before.has(item.seq));
        if (fresh.length || this.state.needsReload) {
          this.onItems(fresh, this.state.needsReload);
          this.state = { ...this.state, needsReload: false };
          await cacheSet("feed", this.state);
        }
        failures = 0;
        established = true;
        this.onStatus("live");
      } catch (error) {
        if (error instanceof Unauthorized) {
          this.onStatus("unpaired");
          this.running = false;
          return;
        }
        if (!this.running) return;
        if ((error as Error).name === "AbortError" && this.appState === "active") continue; // woken on purpose
        failures += 1;
        this.onStatus("offline");
        await new Promise((resolve) => setTimeout(resolve, backoffMs(failures - 1)));
      }
    }
  }
}
