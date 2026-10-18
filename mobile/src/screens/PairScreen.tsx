import React, { useState } from "react";
import { KeyboardAvoidingView, Platform, ScrollView, TextInput } from "react-native";
import * as Device from "expo-device";

import { HubClient, type Credentials } from "../api";
import { hubAddressWarning } from "../logic/feed";
import { saveCredentials } from "../storage";
import { Button, Card, Label, useTheme } from "../ui";

export function PairScreen({ onPaired }: { onPaired: (creds: Credentials) => void }) {
  const theme = useTheme();
  const [hubUrl, setHubUrl] = useState("http://");
  const [code, setCode] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const warning = hubUrl.length > 8 ? hubAddressWarning(hubUrl) : "";
  const input = { borderWidth: 1, borderColor: theme.border, borderRadius: 10, padding: 12, color: theme.text, marginTop: 8, fontSize: 16 };

  async function pair() {
    setBusy(true);
    setError("");
    try {
      const creds = await HubClient.pair(hubUrl.trim(), code.trim(), Device.deviceName || "Phone", Platform.OS);
      await saveCredentials(creds);
      onPaired(creds);
    } catch (problem) {
      setError((problem as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <KeyboardAvoidingView behavior={Platform.OS === "ios" ? "padding" : undefined} style={{ flex: 1, backgroundColor: theme.bg }}>
      <ScrollView contentContainerStyle={{ padding: 20, paddingTop: 60 }} keyboardShouldPersistTaps="handled">
        <Label bold size={26}>Sentinel</Label>
        <Label muted>Pair this phone with your Sentinel hub.</Label>
        <Card style={{ marginTop: 20 }}>
          <Label bold>1. Hub address</Label>
          <Label muted>On your home network or VPN, for example http://192.168.1.20:8080. Never open Sentinel to the internet.</Label>
          <TextInput value={hubUrl} onChangeText={setHubUrl} autoCapitalize="none" autoCorrect={false} keyboardType="url" style={input} accessibilityLabel="Hub address" />
          {warning ? <Label muted>{warning}</Label> : null}
        </Card>
        <Card>
          <Label bold>2. Pairing code</Label>
          <Label muted>On the hub: Settings → Mobile app → Pair a phone, or run "python -m sentinel.interactive pair". The code works once, for 10 minutes.</Label>
          <TextInput value={code} onChangeText={setCode} autoCapitalize="characters" autoCorrect={false} placeholder="ABCD-EFGH" placeholderTextColor={theme.muted}
            style={input} accessibilityLabel="Pairing code" />
        </Card>
        {error ? <Label>{error}</Label> : null}
        <Button label={busy ? "Pairing…" : "Pair this phone"} kind="primary" disabled={busy || !code || !!warning} onPress={pair} />
      </ScrollView>
    </KeyboardAvoidingView>
  );
}
