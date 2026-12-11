// One incident: what was observed (and what was inferred), why the Guardian assessed
// it as it did, evidence, and the owner's quick feedback.

import React, { useEffect, useState } from "react";
import { Image, ScrollView, View } from "react-native";
import { useVideoPlayer, VideoView } from "expo-video";

import type { HubClient } from "../api";
import { clock } from "../logic/feed";
import { Button, Card, CLASSIFICATION_LABEL, Label, styles, useTheme } from "../ui";

const ACTIONS: [string, string][] = [
  ["expected", "Expected visitors"], ["friends_family", "Friends or family"], ["false_alarm", "False alarm"],
  ["not_sure", "Not sure"], ["investigate", "Investigate"], ["real_concern", "Real concern"],
];

/** A clip, fetched with the phone's token in a header (tokens never go in URLs). */
function Clip({ client, path }: { client: HubClient; path: string }) {
  const theme = useTheme();
  const player = useVideoPlayer(client.imageSource(`/api/v1/app/media/${path}`));
  return <VideoView player={player} nativeControls fullscreenOptions={{ enable: true }}
    style={{ width: "100%", aspectRatio: 16 / 9, borderRadius: 8, backgroundColor: theme.border, marginTop: 6 }} />;
}

export function IncidentScreen({ client, incidentId, close, showCameras }: { client: HubClient; incidentId: string; close: () => void; showCameras: () => void }) {
  const theme = useTheme();
  const [data, setData] = useState<any>(null);
  const [note, setNote] = useState("");

  useEffect(() => { client.incident(incidentId).then(setData).catch((error) => setNote((error as Error).message)); }, [client, incidentId]);

  async function act(action: string) {
    try {
      const result = await client.incidentAction(incidentId, action);
      setNote(result.text);
      setData(result.incident);
    } catch (error) {
      setNote((error as Error).message);
    }
  }

  if (!data) return <ScrollView contentContainerStyle={{ padding: 12 }}><Label>{note || "Loading…"}</Label><Button label="Back" onPress={close} /></ScrollView>;
  const { incident, assessment } = data;
  const evidence = [incident.snapshot_path && { type: "snapshot", path: incident.snapshot_path },
    ...(incident.clip_paths || []).map((path: string) => ({ type: "clip", path }))].filter(Boolean) as { type: string; path: string }[];

  return (
    <ScrollView contentContainerStyle={{ padding: 12 }}>
      <Button label="‹ Back" onPress={close} />
      <Card>
        <Label bold size={18}>{incident.title}</Label>
        <Label muted>{clock(incident.opened_ms)}–{clock(incident.updated_ms)} · severity {incident.severity} · {incident.status}</Label>
        {assessment ? <Label bold>{CLASSIFICATION_LABEL[assessment.classification] || assessment.classification}: {assessment.recommended_text}</Label> : null}
      </Card>
      {assessment ? (
        <>
          <Card>
            <Label bold>What was observed</Label>
            {assessment.observed.map((item: any, index: number) => (
              <Label key={index}>{clock(item.time_ms)} {item.text}{item.basis === "inferred" ? " (linked between cameras by timing; may be wrong)" : ""}</Label>
            ))}
          </Card>
          <Card>
            <Label bold>Why Sentinel assessed it this way</Label>
            {assessment.reasons.map((reason: string) => <Label key={reason}>• {reason}</Label>)}
            {assessment.context.map((item: any, index: number) => <Label key={index} muted>{item.text}</Label>)}
            <Label muted>{assessment.confidence?.note}</Label>
            <Label muted>{assessment.alert_note}</Label>
          </Card>
        </>
      ) : null}
      <Card>
        <Label bold>Evidence</Label>
        {evidence.length === 0 ? <Label muted>No snapshot or clip was kept.</Label> : null}
        {evidence.map((item) => item.type === "snapshot" ? (
          <Image key={item.path} source={client.imageSource(`/api/v1/app/media/${item.path}`)} accessibilityLabel="Snapshot"
            style={{ width: "100%", aspectRatio: 16 / 9, borderRadius: 8, backgroundColor: theme.border, marginTop: 6 }} />
        ) : (
          <Clip key={item.path} client={client} path={item.path} />
        ))}
        <Button label="Show cameras" onPress={showCameras} />
      </Card>
      <Card>
        <Label bold>Your answer</Label>
        <Label muted>This helps Sentinel describe similar activity. It never changes your rules or alerts, and never trusts or enrolls anyone.</Label>
        <View style={styles.row}>{ACTIONS.map(([id, label]) => <Button key={id} label={label} onPress={() => act(id)} />)}</View>
        {note ? <Label>{note}</Label> : null}
      </Card>
      {(data.conversation || []).length ? (
        <Card>
          <Label bold>Conversation about this incident</Label>
          {data.conversation.map((message: any) => <Label key={message.message_id}>{message.role === "owner" ? "You" : "Sentinel"}: {message.text}</Label>)}
        </Card>
      ) : null}
    </ScrollView>
  );
}
