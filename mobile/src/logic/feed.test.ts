/// <reference types="node" />
// Run: node --test mobile/src/logic/feed.test.ts   (Node 22.6+ strips the types; nothing to install)
import assert from "node:assert/strict";
import { test } from "node:test";

import { backoffMs, coverageView, hubAddressWarning, mergePage, notifiable, quickAction, type FeedItem } from "./feed.ts";

const item = (seq: number, kind = "chat", payload: Record<string, any> = {}): FeedItem => ({ seq, kind, created_ms: seq, dedupe_key: "", payload });

test("disconnected, stale and legacy cached coverage never claims current monitoring", () => {
  const now = 1_800_000_000_000;
  const home = { _receivedAtMs: now - 1000 };
  assert.equal(coverageView(home, true, now).current, true);
  for (const view of [coverageView(home, false, now), coverageView(home, true, now + 60_000),
                      coverageView({}, true, now), coverageView({ _receivedAtMs: now + 1000 }, true, now)]) {
    assert.equal(view.current, false);
    assert.equal(view.title, "Last confirmed status");
    assert.match(view.note, /Current monitoring cannot be verified/);
  }
});

test("muted items stay in the feed without phone-local notifications", () => {
  for (const kind of ["question", "alert", "watch", "system"]) {
    assert.equal(notifiable(item(1, kind)), true);
    assert.equal(notifiable(item(2, kind, { notify: false })), false);
  }
});

test("sync pages merge in order without duplicates", () => {
  let state = { lastSeq: 0, items: [] as FeedItem[], needsReload: false };
  state = mergePage(state, { items: [item(1), item(2)], last_seq: 2, gap: false, head: 2 });
  state = mergePage(state, { items: [item(2), item(3)], last_seq: 3, gap: false, head: 3 }); // a retried request repeats item 2
  assert.deepEqual(state.items.map((i) => i.seq), [1, 2, 3]);
  assert.equal(state.lastSeq, 3);
  const gap = mergePage(state, { items: [], last_seq: 3, gap: true, head: 3 });
  assert.equal(gap.needsReload, true, "a gap tells the app to reload its lists");
});

test("reconnection backs off and is capped", () => {
  assert.equal(backoffMs(0, () => 0.5), 1000);
  assert.equal(backoffMs(3, () => 0.5), 8000);
  assert.equal(backoffMs(20, () => 0.5), 60000);
});

test("notification buttons map only to allowed actions", () => {
  const question = item(5, "question", { question_id: "q1", quick_replies: [{ id: "expected" }, { id: "unsure" }] });
  assert.deepEqual(quickAction(question, "expected"), { type: "answer", questionId: "q1", replyId: "expected" });
  assert.equal(quickAction(question, "enroll"), null, "unknown buttons do nothing");
  const alert = item(6, "alert", { incident_id: "i1", actions: ["expected", "false_alarm", "investigate"] });
  assert.deepEqual(quickAction(alert, "false_alarm"), { type: "incident", incidentId: "i1", action: "false_alarm" });
  assert.deepEqual(quickAction(alert, "investigate"), { type: "open", screen: "incident", incidentId: "i1" });
  assert.deepEqual(quickAction(alert, "show_cameras"), { type: "open", screen: "cameras" });
});

test("hub address must be on the home network or a VPN", () => {
  assert.equal(hubAddressWarning("http://192.168.1.20:8080"), "");
  assert.equal(hubAddressWarning("http://100.101.102.103:8080"), "");
  assert.equal(hubAddressWarning("https://sentinel.tail1234.ts.net"), "");
  assert.match(hubAddressWarning("http://203.0.113.9:8080"), /internet address/);
  assert.match(hubAddressWarning("not a url"), /valid address/);
});
