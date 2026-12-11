// Live activity: what Sentinel says is happening, camera coverage, questions waiting,
// open and recent incidents with the Guardian's assessment, expected visits and watches.

import React, { useEffect, useState } from "react";
import { Image, RefreshControl, ScrollView, View } from "react-native";

import type { HubClient } from "../api";
import { clock, coverageView } from "../logic/feed";
import { Button, Card, CLASSIFICATION_LABEL, classificationColor, Label, styles, useTheme } from "../ui";

export function ActivityScreen({ client, home, connected, reload, openIncident, showCameras }: {
  client: HubClient; home: any; connected: boolean; reload: () => Promise<void>; openIncident: (id: string) => void; showCameras: boolean;
}) {
  const theme = useTheme();
  const [cameras, setCameras] = useState<any[]>([]);
  const [tick, setTick] = useState(0);
  const [refreshing, setRefreshing] = useState(false);

  useEffect(() => { client.cameras().then(setCameras).catch(() => undefined); }, [client, home]);
  useEffect(() => {
    const timer = setInterval(() => setTick((value) => value + 1), 5000); // camera pictures refresh while this screen is open
    return () => clearInterval(timer);
  }, []);

  async function refresh() {
    setRefreshing(true);
    await reload().finally(() => setRefreshing(false));
  }

  if (!home) return <Card><Label>Connecting to Sentinel…</Label></Card>;
  const coverage = home.coverage || {};
  const view = coverageView(home, connected);
  const incidents = [...(home.open_incidents || []), ...(home.recent_incidents || []).filter((i: any) => i.status !== "open")].slice(0, 20);

  return (
    <ScrollView contentContainerStyle={{ padding: 12 }} refreshControl={<RefreshControl refreshing={refreshing} onRefresh={refresh} />}>
      <Card>
        <Label bold size={17}>{view.title}</Label>
        {view.note ? <Label>{view.note}</Label> : null}
        <Label>{view.current ? home.status_text : `At the last update: ${home.status_text}`}</Label>
        <Label muted>
          {view.current ? "AI monitoring verified" : "Last confirmed AI monitoring"} on {Math.max(0, (coverage.monitoring || 0) - (coverage.unverified || 0))} of {coverage.total || 0} cameras · arm mode {home.settings?.arm_mode}
        </Label>
      </Card>

      {(home.questions || []).map((question: any) => (
        <Card key={question.question_id} style={{ borderColor: theme.accent }}>
          <Label bold>Sentinel asks</Label>
          <Label>{question.text}</Label>
          <View style={styles.row}>
            {question.quick_replies.map((reply: any) => (
              <Button key={reply.id} label={reply.label} onPress={() => client.answer(question.question_id, reply.id).then(reload)} />
            ))}
            <Button label="Open" onPress={() => openIncident(question.incident_id)} />
          </View>
        </Card>
      ))}

      {(showCameras || cameras.length) ? (
        <Card>
          <Label bold size={17}>Cameras</Label>
          {cameras.map((camera) => (
            <View key={camera.camera_id} style={{ marginTop: 10 }}>
              <Label>{camera.name} · {view.current ? "" : "last confirmed: "}{String(camera.state).replace(/_/g, " ")}{!view.current || camera.state !== "monitoring" ? " (picture may be old)" : ""}</Label>
              <Image key={`${camera.camera_id}-${tick}`} source={client.imageSource(camera.snapshot)} accessibilityLabel={`Latest picture from ${camera.name}`}
                style={{ width: "100%", aspectRatio: 16 / 9, borderRadius: 8, backgroundColor: theme.border, marginTop: 4 }} />
            </View>
          ))}
        </Card>
      ) : null}

      <Label bold size={17}>Incidents</Label>
      {incidents.length === 0 ? <Card><Label muted>No incidents recorded recently.</Label></Card> : null}
      {incidents.map((incident: any) => {
        const assessment = incident.assessment;
        return (
          <Card key={incident.incident_id}>
            <View style={[styles.row, { justifyContent: "space-between" }]}>
              <Label bold>{incident.title}</Label>
              <Label muted>{clock(incident.opened_ms)} · {incident.severity}</Label>
            </View>
            {assessment ? (
              <>
                <Label><Label bold>{CLASSIFICATION_LABEL[assessment.classification] || assessment.classification}</Label></Label>
                <View style={{ height: 3, backgroundColor: classificationColor(theme, assessment.classification), marginVertical: 6, borderRadius: 2 }} />
                <Label muted>{(assessment.reasons || []).join("; ")}</Label>
                {assessment.confidence?.detection != null ? (
                  <Label muted>Detector confidence {Math.round(assessment.confidence.detection * 100)}% (not calibrated on this property yet)</Label>
                ) : null}
              </>
            ) : null}
            {incident.resolution ? <Label muted>Your answer: {String(incident.resolution).replace(/_/g, " ")}</Label> : null}
            <Button label="Details" onPress={() => openIncident(incident.incident_id)} />
          </Card>
        );
      })}

      {(home.expected_visits || []).length || (home.watches || []).length ? <Label bold size={17}>Temporary instructions</Label> : null}
      {(home.expected_visits || []).map((visit: any) => (
        <Card key={visit.visit_id}>
          <Label>Expecting {visit.people ? `${visit.people} ` : ""}visitor{visit.people === 1 ? "" : "s"} {clock(visit.start_ms)}–{clock(visit.end_ms)}</Label>
          <Button label="Cancel" onPress={() => client.cancelVisit(visit.visit_id).then(reload)} />
        </Card>
      ))}
      {(home.watches || []).map((watch: any) => (
        <Card key={watch.watch_id}>
          <Label>Letting you know about {watch.categories.join(" or ")} in {watch.zone_names.join(", ")} until {clock(watch.until_ms)}</Label>
          <Button label="Stop" onPress={() => client.cancelWatch(watch.watch_id).then(reload)} />
        </Card>
      ))}
    </ScrollView>
  );
}
