// The Guardian conversation: the owner's main screen. Messages come from the hub's
// stored conversation (guardian questions included), so they survive app restarts and
// show on every paired phone.

import React, { useEffect, useMemo, useRef, useState } from "react";
import { FlatList, Image, KeyboardAvoidingView, Platform, Pressable, Text, TextInput, View } from "react-native";

import type { HubClient } from "../api";
import { clock } from "../logic/feed";
import { cacheGet, cacheSet } from "../storage";
import { Button, Card, Chip, Label, styles, useTheme } from "../ui";
import { recognizer, speak, stripWakeWord, type VoicePrefs } from "../voice";

type Message = { message_id: string; role: "owner" | "guardian"; kind: string; text: string; created_ms: number; cards?: any[];
                 suggestions?: string[]; question_id?: string; pending?: boolean; source?: string; provider?: string };

const THINKING: Message = { message_id: "thinking", role: "guardian", kind: "thinking", text: "Sentinel is checking…", created_ms: 0 };

export function ChatScreen({ client, refreshKey, openQuestions, voice, openIncident, openCameras, onChanged }: {
  client: HubClient; refreshKey: number; openQuestions: any[]; voice: VoicePrefs; openIncident: (id: string) => void; openCameras: () => void;
  onChanged: () => void;
}) {
  const theme = useTheme();
  const [messages, setMessages] = useState<Message[]>([]);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [listening, setListening] = useState(false);
  const [voiceNote, setVoiceNote] = useState("");
  const list = useRef<FlatList<Message>>(null);
  const rec = useMemo(() => recognizer(voice), [voice]);

  useEffect(() => { void cacheGet<Message[]>("chat", []).then((cached) => cached.length && setMessages(cached)); }, []);
  useEffect(() => {
    client.chatHistory().then((rows) => { setMessages(rows as Message[]); void cacheSet("chat", rows.slice(-100)); }).catch(() => undefined);
  }, [client, refreshKey]);

  async function send(value: string) {
    const clean = stripWakeWord(value);
    if (!clean || busy) return;
    setText("");
    setBusy(true);
    const local: Message = { message_id: `local-${Date.now()}`, role: "owner", kind: "chat", text: clean, created_ms: Date.now(), pending: true };
    setMessages((current) => [...current, local]);
    try {
      const result = await client.chat(clean);
      setMessages((current) => [...current.filter((m) => m.message_id !== local.message_id),
        { ...local, message_id: result.owner.message_id, text: result.owner.text, pending: false }, result.reply]);
      speak(result.reply.text, voice);
      onChanged();
    } catch (error) {
      setMessages((current) => [...current.filter((m) => m.message_id !== local.message_id),
        { ...local, pending: false }, { message_id: `err-${Date.now()}`, role: "guardian", kind: "error", created_ms: Date.now(),
          text: `I couldn't reach Sentinel (${(error as Error).message}). Your cameras keep monitoring; try again when connected.` }]);
    } finally {
      setBusy(false);
    }
  }

  async function act(run: () => Promise<any>) {
    try {
      const result = await run();
      if (result?.text || result?.acknowledgement) {
        setMessages((current) => [...current, { message_id: `ack-${Date.now()}`, role: "guardian", kind: "ack", created_ms: Date.now(),
          text: result.text || result.acknowledgement }]);
      }
      onChanged();
    } catch (error) {
      setVoiceNote((error as Error).message);
    }
  }

  async function toggleVoice() {
    const { recognizer: active, reason } = rec;
    if (!active) { setVoiceNote(reason); return; }
    if (listening) { active.stop(); setListening(false); return; }
    const problem = await active.start((heard, final) => { setText(heard); if (final) { setListening(false); void send(heard); } },
      (error) => { setListening(false); if (error) setVoiceNote(error); });
    if (problem) setVoiceNote(problem); else { setVoiceNote(""); setListening(true); }
  }

  function renderCard(card: any, index: number) {
    switch (card.type) {
      case "proposal":
        return (
          <View key={index} style={styles.row}>
            <Button label="Save" kind="primary" onPress={() => act(() => client.confirmProposal(card.proposal.id, "confirm"))} />
            <Button label="No" onPress={() => act(() => client.confirmProposal(card.proposal.id, "cancel"))} />
          </View>
        );
      case "expected_visit":
        return <Button key={index} label="Undo" onPress={() => act(() => client.cancelVisit(card.visit.visit_id).then(() => ({ text: "Removed that expected visit." })))} />;
      case "watch":
        return <Button key={index} label="Stop letting me know" onPress={() => act(() => client.cancelWatch(card.watch.watch_id).then(() => ({ text: "Stopped." })))} />;
      case "camera":
        return (
          <View key={index} style={{ marginTop: 8 }}>
            <Label muted>{card.name}: {String(card.state).replace(/_/g, " ")}</Label>
            <Image source={client.imageSource(card.snapshot)} style={{ width: "100%", aspectRatio: 16 / 9, borderRadius: 8, backgroundColor: theme.border }}
              accessibilityLabel={`Latest picture from ${card.name}`} />
          </View>
        );
      case "incident":
        return <Button key={index} label="Open incident" onPress={() => openIncident(card.incident_id)} />;
      case "question":  // the AI (or an unclear reply) asks the owner to choose: only a tap records the answer
        return (
          <View key={index} style={styles.row}>
            {(card.question.quick_replies || []).map((reply: any) => (
              <Button key={reply.id} label={reply.label} onPress={() => act(() => client.answer(card.question.question_id, reply.id))} />
            ))}
          </View>
        );
      case "note":
        return <Button key={index} label="Forget this" onPress={() => act(() => client.deleteNote(card.note.note_id).then(() => ({ text: "Forgotten." })))} />;
      default:
        return null;
    }
  }

  function renderItem({ item }: { item: Message }) {
    const mine = item.role === "owner";
    const question = item.kind === "question" ? openQuestions.find((q) => q.question_id === item.question_id) : null;
    return (
      <View style={{ alignItems: mine ? "flex-end" : "flex-start", marginVertical: 4 }}>
        <View style={{ maxWidth: "88%", backgroundColor: mine ? theme.accent : theme.card, borderColor: theme.border, borderWidth: mine ? 0 : 1,
                       borderRadius: 14, padding: 12, opacity: item.pending ? 0.6 : 1 }}>
          <Text style={{ color: mine ? "#fff" : theme.text, fontSize: 15, lineHeight: 21, fontStyle: item.kind === "thinking" ? "italic" : "normal" }}>{item.text}</Text>
          {(item.cards || []).map(renderCard)}
          {question ? (
            <View style={styles.row}>
              {question.quick_replies.map((reply: any) => (
                <Button key={reply.id} label={reply.label} onPress={() => act(() => client.answer(question.question_id, reply.id))} />
              ))}
              <Button label="Show cameras" onPress={openCameras} />
            </View>
          ) : null}
          {!mine && item.suggestions?.length ? (
            <View style={styles.row}>{item.suggestions.map((s) => <Chip key={s} label={s} onPress={() => (s === "Show cameras" ? openCameras() : send(s))} />)}</View>
          ) : null}
        </View>
        {item.kind !== "thinking" ? (
          <Label muted size={11}>{clock(item.created_ms)}{!mine && item.source === "ai" ? ` · answered with ${item.provider === "deepseek" ? "DeepSeek" : "AI"}` : ""}</Label>
        ) : null}
      </View>
    );
  }

  return (
    <KeyboardAvoidingView behavior={Platform.OS === "ios" ? "padding" : undefined} style={{ flex: 1 }} keyboardVerticalOffset={90}>
      <FlatList ref={list} data={busy ? [...messages, THINKING] : messages} keyExtractor={(m) => m.message_id} renderItem={renderItem} contentContainerStyle={{ padding: 12 }}
        onContentSizeChange={() => list.current?.scrollToEnd({ animated: true })}
        ListEmptyComponent={<Card><Label>Ask me anything about your property, for example "What's happening outside?" or "Did anyone come by today?"</Label></Card>} />
      {voiceNote ? <Label muted>{voiceNote}</Label> : null}
      <View style={[styles.row, { padding: 8, borderTopWidth: 1, borderColor: theme.border, flexWrap: "nowrap" }]}>
        <TextInput value={text} onChangeText={setText} placeholder="Message Sentinel" placeholderTextColor={theme.muted} onSubmitEditing={() => send(text)}
          style={{ flex: 1, borderWidth: 1, borderColor: theme.border, borderRadius: 20, paddingHorizontal: 14, paddingVertical: 10, color: theme.text }}
          accessibilityLabel="Message Sentinel" returnKeyType="send" />
        {/* Without the native recognizer (Expo Go) the button is dimmed and a tap explains why; typing and keyboard dictation still work. */}
        <Pressable onPress={toggleVoice} accessibilityLabel={listening ? "Stop listening" : "Speak to Sentinel"}
          accessibilityState={{ disabled: !rec.recognizer }} accessibilityHint={rec.recognizer ? undefined : rec.reason}
          style={{ padding: 10, opacity: rec.recognizer ? 1 : 0.35 }}>
          <Label bold>{listening ? "■" : "🎤"}</Label>
        </Pressable>
        <Button label="Send" kind="primary" disabled={busy || !text.trim()} onPress={() => send(text)} />
      </View>
    </KeyboardAvoidingView>
  );
}
