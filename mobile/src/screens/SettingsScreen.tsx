// Settings: Guardian personality, notifications and quiet hours, alert sensitivity
// and arm mode (asked to confirm), voice, memory review and deletion, household
// members (consent withdrawal only; enrollment is on the hub), this phone.

import React, { useEffect, useState } from "react";
import { Alert, ScrollView, Switch, TextInput, View } from "react-native";

import type { HubClient } from "../api";
import { Button, Card, Label, styles, useTheme } from "../ui";
import { DEFAULT_VOICE, type VoicePrefs } from "../voice";

const PERSONALITIES: [string, string, string][] = [
  ["quiet_security", "Quiet Security", "Only important alerts and necessary questions."],
  ["standard_guardian", "Standard Guardian", "Balanced, with occasional questions."],
  ["companion_guardian", "Companion Guardian", "More conversational; explains things proactively."],
];

export function SettingsScreen({ client, pushNote, onVoice, onUnpaired }: {
  client: HubClient; pushNote: string; onVoice: (voice: VoicePrefs) => void; onUnpaired: () => void;
}) {
  const theme = useTheme();
  const [settings, setSettings] = useState<any>(null);
  const [memory, setMemory] = useState<any>(null);
  const [ai, setAi] = useState<any>(null);
  const [message, setMessage] = useState("");
  const input = { borderWidth: 1, borderColor: theme.border, borderRadius: 8, padding: 8, color: theme.text, width: 80, marginRight: 8 };

  const load = () => {
    client.settings().then(setSettings).catch((error) => setMessage((error as Error).message));
    client.memory().then(setMemory).catch(() => undefined);
    client.ai().then(setAi).catch(() => undefined);
  };
  useEffect(load, [client]);

  async function save(changes: Record<string, unknown>) {
    try {
      setSettings(await client.saveSettings(changes));
      setMessage("Saved.");
    } catch (error) {
      setMessage((error as Error).message);
    }
  }

  function confirmAlertChange(changes: Record<string, unknown>, what: string) {
    Alert.alert("Change when alerts go out?", `${what} changes which activity sends you alerts.`, [
      { text: "Cancel", style: "cancel" },
      { text: "Change", onPress: () => save({ ...changes, confirm: true }) },
    ]);
  }

  function forget(layer: string, label: string) {
    Alert.alert(`Delete ${label}?`, "This can't be undone.", [
      { text: "Cancel", style: "cancel" },
      { text: "Delete", style: "destructive", onPress: () => client.forget(layer).then(load).catch((e) => setMessage((e as Error).message)) },
    ]);
  }

  function withdraw(member: any) {
    Alert.alert(`Withdraw ${member.display_name}'s consent?`, "Their face templates are deleted now and their name is removed from stored events.", [
      { text: "Cancel", style: "cancel" },
      { text: "Withdraw", style: "destructive", onPress: () => client.request("DELETE", `/api/v1/app/household/${member.member_id}`, { confirm: true }).then(load) },
    ]);
  }

  async function saveVoice(changes: Partial<VoicePrefs>) {
    const voice = { ...(settings?.voice || DEFAULT_VOICE), ...changes };
    await client.saveVoice(voice);
    setSettings({ ...settings, voice });
    onVoice(voice);
  }

  if (!settings) return <ScrollView contentContainerStyle={{ padding: 12 }}><Label>{message || "Loading…"}</Label></ScrollView>;
  const prefs = settings.preferences || {};
  const voice: VoicePrefs = settings.voice || DEFAULT_VOICE;
  const quiet = prefs.quiet_hours;

  return (
    <ScrollView contentContainerStyle={{ padding: 12 }}>
      {message ? <Card><Label>{message}</Label></Card> : null}
      <Card>
        <Label bold size={17}>Guardian personality</Label>
        <Label muted>Changes how Sentinel talks and how often it asks, never what it detects or alerts.</Label>
        {PERSONALITIES.map(([id, name, description]) => (
          <Button key={id} label={`${prefs.personality === id ? "● " : ""}${name}: ${description}`} kind={prefs.personality === id ? "primary" : "plain"}
            onPress={() => save({ personality: id })} />
        ))}
      </Card>
      <Card>
        <Label bold size={17}>Notifications</Label>
        <Label muted>{pushNote || `Push is on (${settings.push.content === "minimal" ? "no details leave the hub" : "short summaries"}).`}</Label>
        <View style={[styles.row, { marginTop: 8 }]}>
          <Label>Quiet hours  </Label>
          <TextInput style={input} defaultValue={quiet?.start || ""} placeholder="22:00" placeholderTextColor={theme.muted}
            onEndEditing={(e) => e.nativeEvent.text && save({ quiet_hours: { start: e.nativeEvent.text, end: quiet?.end || "07:00" } })} />
          <TextInput style={input} defaultValue={quiet?.end || ""} placeholder="07:00" placeholderTextColor={theme.muted}
            onEndEditing={(e) => e.nativeEvent.text && save({ quiet_hours: { start: quiet?.start || "22:00", end: e.nativeEvent.text } })} />
          <Button label="Off" onPress={() => save({ quiet_hours: null })} />
        </View>
        <Label muted>Questions wait for the end of quiet hours; urgent alerts never do.</Label>
        <Label bold>Alert sensitivity</Label>
        <View style={styles.row}>
          {["low", "normal", "high"].map((level) => (
            <Button key={level} label={level} kind={settings.sensitivity === level ? "primary" : "plain"}
              onPress={() => confirmAlertChange({ sensitivity: level }, `Sensitivity "${level}"`)} />
          ))}
        </View>
        <Label bold>Arm mode</Label>
        <View style={styles.row}>
          {["home", "away", "night", "vacation", "disarmed"].map((mode) => (
            <Button key={mode} label={mode} kind={settings.arm_mode === mode ? "primary" : "plain"} onPress={() => confirmAlertChange({ arm_mode: mode }, `Arm mode "${mode}"`)} />
          ))}
        </View>
      </Card>
      {ai ? (
        <Card>
          <Label bold size={17}>Conversation AI</Label>
          <Label>{ai.mode === "ai" ? `Answers come from ${ai.provider_display || "DeepSeek"} (${ai.model}), through your hub.`
            : "Answers come from Sentinel on your hub."}</Label>
          {ai.reason ? <Label muted>{ai.reason}</Label> : null}
          {(ai.setup || []).map((step: string, index: number) => <Label key={index} muted>{index + 1}. {step}</Label>)}
          {ai.usage_today && ai.configured_provider !== "none" ? (
            <Label muted>Today: {ai.usage_today.turns} questions, {(ai.usage_today.input_tokens + ai.usage_today.cached_input_tokens + ai.usage_today.output_tokens).toLocaleString()} of {ai.limits.daily_token_limit.toLocaleString()} tokens
              {ai.limits.prices_set ? `, about ${ai.usage_today.estimated_cost.toFixed(3)} spent` : ""}.</Label>
          ) : null}
          {(ai.privacy || []).map((line: string, index: number) => <Label key={`p${index}`} muted size={12}>{line}</Label>)}
          <Label muted size={12}>The AI key stays on the hub. Turning the AI on or off is done on the hub (Guide → Assistant settings).</Label>
        </Card>
      ) : null}
      <Card>
        <Label bold size={17}>Voice</Label>
        <View style={[styles.row, { justifyContent: "space-between" }]}><Label>Speak Sentinel's replies</Label>
          <Switch value={voice.speak_replies} onValueChange={(value) => saveVoice({ speak_replies: value })} /></View>
        <View style={[styles.row, { justifyContent: "space-between" }]}><Label>Recognize speech on this phone only</Label>
          <Switch value={voice.on_device_recognition_only} onValueChange={(value) => saveVoice({ on_device_recognition_only: value })} /></View>
        <Label muted>With "on this phone only", audio never leaves the phone; turning it off may send audio to Apple or Google for recognition.</Label>
        <View style={styles.row}>{[0.8, 1.0, 1.2].map((rate) => <Button key={rate} label={`Speed ${rate}`} kind={voice.rate === rate ? "primary" : "plain"} onPress={() => saveVoice({ rate })} />)}</View>
      </Card>
      <Card>
        <Label bold size={17}>Privacy and memory</Label>
        <View style={[styles.row, { justifyContent: "space-between" }]}><Label>Remember our conversations</Label>
          <Switch value={!!prefs.remember_conversations} onValueChange={(value) => save({ remember_conversations: value })} /></View>
        {memory ? (
          <>
            <Label muted>Kept {Object.entries(memory.retention_days || {}).map(([k, v]) => `${k.replace(/_/g, " ")} ${v} days`).join(", ")}.</Label>
            <Label>Temporary: {memory.temporary_instructions.expected_visits.length} expected visits, {memory.temporary_instructions.watches.length} watches</Label>
            <Label>Confirmed by you: {memory.owner_confirmed_preferences.weekly_visits.length} weekly visit preference(s)</Label>
            {memory.owner_confirmed_preferences.weekly_visits.map((weekly: any) => (
              <View key={weekly.standing_id} style={styles.row}>
                <Label muted>“{weekly.note}” ({weekly.start}–{weekly.end})</Label>
                <Button label="Delete" onPress={() => client.deleteWeekly(weekly.standing_id).then(load)} />
              </View>
            ))}
            <Label>Notes you asked me to remember: {(memory.owner_confirmed_preferences.notes || []).length}</Label>
            {(memory.owner_confirmed_preferences.notes || []).map((note: any) => (
              <View key={note.note_id} style={styles.row}>
                <Label muted>“{note.text}”</Label>
                <Button label="Delete" onPress={() => client.deleteNote(note.note_id).then(load)} />
              </View>
            ))}
            <Label>Learned routines: {(memory.learned_routines.baselines || []).length} places (counts by place and hour, nobody tracked)</Label>
            <Label>Your feedback: {memory.owner_feedback.length} answers</Label>
            <View style={styles.row}>
              <Button label="Delete conversation" onPress={() => forget("conversation", "the conversation")} />
              <Button label="Delete feedback" onPress={() => forget("feedback", "your feedback")} />
              <Button label="Delete routines" onPress={() => forget("routine", "learned routines")} />
              <Button label="Delete weekly visits" onPress={() => forget("weekly_visits", "weekly visit preferences")} />
              <Button label="Delete notes" onPress={() => forget("notes", "the notes you asked me to remember")} />
            </View>
          </>
        ) : null}
      </Card>
      <Card>
        <Label bold size={17}>Household members</Label>
        <Label muted>{memory?.verified_identity?.note}</Label>
        {(memory?.verified_identity?.household_members || []).map((member: any) => (
          <View key={member.member_id} style={styles.row}>
            <Label>{member.display_name}</Label>
            <Button label="Withdraw consent" kind="danger" onPress={() => withdraw(member)} />
          </View>
        ))}
        <Label muted>Add members on the hub (Setup → Household members), with their consent. A chat answer never adds anyone.</Label>
      </Card>
      <Card>
        <Label bold size={17}>This phone</Label>
        <Button label="Unpair this phone" kind="danger" onPress={() => Alert.alert("Unpair?", "This phone stops receiving Sentinel updates.", [
          { text: "Cancel", style: "cancel" }, { text: "Unpair", style: "destructive", onPress: () => client.unpair().finally(onUnpaired) }])} />
      </Card>
    </ScrollView>
  );
}
