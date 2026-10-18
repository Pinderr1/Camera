// Small shared UI pieces and the colour scheme (light and dark).

import React from "react";
import { Pressable, StyleSheet, Text, useColorScheme, View, type ViewStyle } from "react-native";

export const palette = {
  light: { bg: "#f6f7f9", card: "#ffffff", text: "#14181f", muted: "#5b6472", border: "#dde1e7", accent: "#1f6feb", danger: "#c62828", warn: "#b26a00", ok: "#2e7d32", bubble: "#e8f0fe" },
  dark: { bg: "#0f1216", card: "#171b21", text: "#e7eaee", muted: "#9aa4b2", border: "#2a3038", accent: "#4c8dff", danger: "#ef5350", warn: "#ffb74d", ok: "#66bb6a", bubble: "#1d2a40" },
};

export function useTheme() {
  return useColorScheme() === "dark" ? palette.dark : palette.light;
}

export function Card({ children, style }: { children: React.ReactNode; style?: ViewStyle }) {
  const theme = useTheme();
  return <View style={[styles.card, { backgroundColor: theme.card, borderColor: theme.border }, style]}>{children}</View>;
}

export function Button({ label, onPress, kind = "plain", disabled }: { label: string; onPress: () => void; kind?: "plain" | "primary" | "danger"; disabled?: boolean }) {
  const theme = useTheme();
  const color = kind === "primary" ? theme.accent : kind === "danger" ? theme.danger : theme.card;
  return (
    <Pressable accessibilityRole="button" accessibilityLabel={label} disabled={disabled} onPress={onPress}
      style={({ pressed }) => [styles.button, { backgroundColor: color, borderColor: kind === "plain" ? theme.border : color, opacity: disabled ? 0.5 : pressed ? 0.8 : 1 }]}>
      <Text style={{ color: kind === "plain" ? theme.text : "#fff", fontWeight: "600" }}>{label}</Text>
    </Pressable>
  );
}

export function Chip({ label, onPress }: { label: string; onPress: () => void }) {
  const theme = useTheme();
  return (
    <Pressable accessibilityRole="button" onPress={onPress} style={[styles.chip, { borderColor: theme.accent }]}>
      <Text style={{ color: theme.accent }}>{label}</Text>
    </Pressable>
  );
}

export function Label({ children, muted, bold, size }: { children: React.ReactNode; muted?: boolean; bold?: boolean; size?: number }) {
  const theme = useTheme();
  return <Text style={{ color: muted ? theme.muted : theme.text, fontWeight: bold ? "700" : "400", fontSize: size ?? 15, lineHeight: (size ?? 15) * 1.35 }}>{children}</Text>;
}

export const CLASSIFICATION_LABEL: Record<string, string> = {
  routine: "Routine", household: "Household", expected: "Expected", unusual: "Unusual (information)", needs_attention: "Needs attention", urgent_review: "Review now",
};

export function classificationColor(theme: typeof palette.light, classification?: string | null): string {
  if (classification === "urgent_review") return theme.danger;
  if (classification === "needs_attention") return theme.warn;
  if (classification === "expected" || classification === "household") return theme.ok;
  return theme.muted;
}

export const styles = StyleSheet.create({
  card: { borderWidth: 1, borderRadius: 12, padding: 14, marginBottom: 10 },
  button: { borderWidth: 1, borderRadius: 10, paddingVertical: 10, paddingHorizontal: 14, marginRight: 8, marginTop: 8, alignItems: "center" },
  chip: { borderWidth: 1, borderRadius: 16, paddingVertical: 6, paddingHorizontal: 12, marginRight: 8, marginTop: 8 },
  row: { flexDirection: "row", flexWrap: "wrap", alignItems: "center" },
});
