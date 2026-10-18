// The device token is kept in the platform's secure storage (Keychain / Android
// Keystore). Lists for offline viewing (last home summary, conversation, feed
// position) are a cache in app storage and are cleared when the phone is unpaired.

import AsyncStorage from "@react-native-async-storage/async-storage";
import * as SecureStore from "expo-secure-store";

import type { Credentials } from "./api";

const CREDS = "sentinel.credentials";
const CACHE = "sentinel.cache.";

export async function loadCredentials(): Promise<Credentials | null> {
  const raw = await SecureStore.getItemAsync(CREDS);
  return raw ? (JSON.parse(raw) as Credentials) : null;
}

export async function saveCredentials(creds: Credentials): Promise<void> {
  await SecureStore.setItemAsync(CREDS, JSON.stringify(creds), { keychainAccessible: SecureStore.WHEN_UNLOCKED_THIS_DEVICE_ONLY });
}

export async function forgetEverything(): Promise<void> {
  await SecureStore.deleteItemAsync(CREDS);
  const keys = (await AsyncStorage.getAllKeys()).filter((key) => key.startsWith(CACHE));
  await AsyncStorage.multiRemove(keys);
}

export async function cacheGet<T>(name: string, fallback: T): Promise<T> {
  try {
    const raw = await AsyncStorage.getItem(CACHE + name);
    return raw ? (JSON.parse(raw) as T) : fallback;
  } catch {
    return fallback;
  }
}

export async function cacheSet(name: string, value: unknown): Promise<void> {
  try {
    await AsyncStorage.setItem(CACHE + name, JSON.stringify(value));
  } catch {
    // a full or unavailable cache only costs offline viewing
  }
}
