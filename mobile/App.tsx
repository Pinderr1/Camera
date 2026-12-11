// Sentinel Interactive Guardian app: pairing, then three tabs (Guardian conversation,
// Activity, Settings) and incident details. The hub stays the source of truth; the app
// caches what it last saw so it can be read offline.

import { StatusBar } from "expo-status-bar";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Pressable, SafeAreaView, View } from "react-native";

import { HubClient, Unauthorized, type Credentials } from "./src/api";
import { notifiable, type FeedItem, type QuickAction } from "./src/logic/feed";
import { handleResponse, notifyLocally, onNotificationResponse, setupNotifications } from "./src/notifications";
import { ActivityScreen } from "./src/screens/ActivityScreen";
import { ChatScreen } from "./src/screens/ChatScreen";
import { IncidentScreen } from "./src/screens/IncidentScreen";
import { PairScreen } from "./src/screens/PairScreen";
import { SettingsScreen } from "./src/screens/SettingsScreen";
import { cacheGet, cacheSet, forgetEverything, loadCredentials } from "./src/storage";
import { SyncLoop, type SyncStatus } from "./src/sync";
import { Label, useTheme } from "./src/ui";
import { DEFAULT_VOICE, type VoicePrefs } from "./src/voice";

type Tab = "guardian" | "activity" | "settings";

export default function App() {
  const theme = useTheme();
  const [creds, setCreds] = useState<Credentials | null | undefined>(undefined);
  const [tab, setTab] = useState<Tab>("guardian");
  const [incidentId, setIncidentId] = useState<string | null>(null);
  const [home, setHome] = useState<any>(null);
  const [status, setStatus] = useState<SyncStatus>("connecting");
  const [chatKey, setChatKey] = useState(0);
  const [pushNote, setPushNote] = useState("");
  const [voice, setVoice] = useState<VoicePrefs>(DEFAULT_VOICE);
  const [showCameras, setShowCameras] = useState(false);
  const pushActive = useRef(false);
  const lastHomeAt = useRef(0);
  const reloading = useRef(false);

  useEffect(() => { loadCredentials().then((stored) => setCreds(stored)); }, []);
  const client = useMemo(() => (creds ? new HubClient(creds) : null), [creds]);

  const unpaired = useCallback(async () => {
    await forgetEverything();
    setCreds(null);
    setHome(null);
    lastHomeAt.current = 0;
  }, []);

  const reload = useCallback(async () => {
    if (!client || reloading.current) return;
    reloading.current = true;
    try {
      const fresh = { ...await client.home(), _receivedAtMs: Date.now() };
      lastHomeAt.current = fresh._receivedAtMs;
      setHome(fresh);
      void cacheSet("home", fresh);
    } catch (error) {
      if (error instanceof Unauthorized) void unpaired();
    } finally {
      reloading.current = false;
    }
  }, [client, unpaired]);

  const open = useCallback((action: QuickAction) => {
    if (action.type !== "open") return;
    if (action.screen === "incident" && action.incidentId) setIncidentId(action.incidentId);
    else { setShowCameras(true); setTab("activity"); }
  }, []);

  useEffect(() => {
    if (!client) return;
    void cacheGet("home", null).then((cached) => cached && setHome((current: any) => current ?? cached));
    void reload();
    client.me().then((me) => me.voice && setVoice(me.voice)).catch(() => undefined);
    void setupNotifications(client).then((note) => { setPushNote(note); pushActive.current = !note; });
    const responses = onNotificationResponse((response) => {
      void handleResponse(client, response, open).then(reload).catch(() => undefined);
    });
    const loop = new SyncLoop(client, (items: FeedItem[], needsReload: boolean) => {
      if (needsReload || items.some((item) => item.kind !== "chat")) void reload();
      if (items.some((item) => item.kind === "chat" || item.kind === "question" || item.kind === "answered")) setChatKey((key) => key + 1);
      if (!pushActive.current) items.filter(notifiable).forEach((item) => void notifyLocally(item));
    }, (next) => {
      setStatus(next);
      if (next === "live" && Date.now() - lastHomeAt.current > 30_000) void reload();
      if (next === "unpaired") void unpaired();
    });
    void loop.start();
    return () => { loop.stop(); responses.remove(); };
  }, [client, reload, open, unpaired]);

  if (creds === undefined) return <SafeAreaView style={{ flex: 1, backgroundColor: theme.bg }} />;
  if (!creds || !client) return <PairScreen onPaired={setCreds} />;

  const banner = status === "offline" ? "Can't reach Sentinel. Showing the last saved information; current monitoring cannot be verified."
    : status === "connecting" ? "Connecting…" : "";

  return (
    <SafeAreaView style={{ flex: 1, backgroundColor: theme.bg }}>
      <StatusBar style="auto" />
      {banner ? <View style={{ backgroundColor: theme.warn, padding: 6 }}><Label>{banner}</Label></View> : null}
      <View style={{ flex: 1 }}>
        {incidentId ? (
          <IncidentScreen client={client} incidentId={incidentId} close={() => { setIncidentId(null); void reload(); }}
            showCameras={() => { setIncidentId(null); setShowCameras(true); setTab("activity"); }} />
        ) : tab === "guardian" ? (
          <ChatScreen client={client} refreshKey={chatKey} openQuestions={home?.questions || []} voice={voice} openIncident={setIncidentId}
            openCameras={() => { setShowCameras(true); setTab("activity"); }} onChanged={reload} />
        ) : tab === "activity" ? (
          <ActivityScreen client={client} home={home} connected={status === "live"} reload={reload} openIncident={setIncidentId} showCameras={showCameras} />
        ) : (
          <SettingsScreen client={client} pushNote={pushNote} onVoice={setVoice} onUnpaired={unpaired} />
        )}
      </View>
      <View style={{ flexDirection: "row", borderTopWidth: 1, borderColor: theme.border, backgroundColor: theme.card }}>
        {([["guardian", "Guardian"], ["activity", `Activity${home?.questions?.length ? ` (${home.questions.length})` : ""}`], ["settings", "Settings"]] as [Tab, string][]).map(([id, label]) => (
          <Pressable key={id} accessibilityRole="tab" accessibilityState={{ selected: tab === id }} onPress={() => { setIncidentId(null); setTab(id); }}
            style={{ flex: 1, padding: 14, alignItems: "center" }}>
            <Label bold={tab === id}>{label}</Label>
          </Pressable>
        ))}
      </View>
    </SafeAreaView>
  );
}
