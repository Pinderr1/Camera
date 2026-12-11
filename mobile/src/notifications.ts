// Notifications with quick-reply buttons. Two paths:
// - push (when the owner turned it on at the hub: `interactive.push.provider: "expo"`), which
//   reaches the phone while the app is closed;
// - local notifications for feed items that arrive while the app is open.
// A button press calls the hub with the phone's token; the hub validates every action.
//
// expo-notifications is loaded only after checking that its native modules are in this build.
// Importing it calls requireNativeModule for each of them at once, and Expo Go does not always
// include them all (Android Expo Go lacks ExpoTopicSubscriptionModule), which would crash the app
// at startup. Without them the app runs without notifications; development and store builds
// include the modules, so nothing changes there.

import { isRunningInExpoGo, requireOptionalNativeModule } from "expo";
import * as Device from "expo-device";
import type * as NotificationsModule from "expo-notifications";
import { Platform } from "react-native";

import type { HubClient } from "./api";
import { itemTitle, quickAction, type FeedItem, type QuickAction } from "./logic/feed";

type Notifications = typeof NotificationsModule;

export const CATEGORIES = {
  guardian_question: [
    { identifier: "expected", buttonTitle: "Yes, expected" },
    { identifier: "not_expected", buttonTitle: "Not expected" },
    { identifier: "unsure", buttonTitle: "Not sure" },
  ],
  guardian_alert: [
    { identifier: "expected", buttonTitle: "Expected" },
    { identifier: "false_alarm", buttonTitle: "False alarm" },
    { identifier: "investigate", buttonTitle: "Investigate", options: { opensAppToForeground: true } },
  ],
  guardian_watch: [{ identifier: "show_cameras", buttonTitle: "Show cameras", options: { opensAppToForeground: true } }],
};

// The native modules expo-notifications 57 requires when it is imported, per platform.
const NATIVE_MODULES = [
  "ExpoBadgeModule", "ExpoBackgroundNotificationTasksModule", "ExpoNotificationCategoriesModule",
  "ExpoNotificationPermissionsModule", "ExpoNotificationPresenter", "ExpoNotificationScheduler",
  "ExpoNotificationsEmitter", "ExpoNotificationsHandlerModule", "ExpoPushTokenManager",
  "NotificationsServerRegistrationModule",
];
const ANDROID_NATIVE_MODULES = ["ExpoNotificationChannelManager", "ExpoNotificationChannelGroupManager", "ExpoTopicSubscriptionModule"];

let loaded: { api: Notifications | null; reason: string } | null = null;

/** expo-notifications, or null with the reason it is unavailable in this build. */
function notifications(): { api: Notifications | null; reason: string } {
  if (loaded) return loaded;
  const unavailable = isRunningInExpoGo()
    ? "Notifications aren't available in Expo Go on this phone; the app still updates while open. A development build has them."
    : "Notifications aren't available in this build of the app; it still updates while open.";
  const needed = Platform.OS === "android" ? [...NATIVE_MODULES, ...ANDROID_NATIVE_MODULES] : NATIVE_MODULES;
  if (needed.some((name) => !requireOptionalNativeModule(name))) {
    loaded = { api: null, reason: unavailable };
    return loaded;
  }
  try {
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    const api: Notifications | undefined = require("expo-notifications");
    if (!api?.setNotificationHandler) throw new Error("expo-notifications did not load");
    api.setNotificationHandler({
      handleNotification: async () => ({ shouldShowBanner: true, shouldShowList: true, shouldPlaySound: true, shouldSetBadge: false } as any),
    });
    loaded = { api, reason: "" };
  } catch {
    loaded = { api: null, reason: unavailable };
  }
  return loaded;
}

export async function setupNotifications(client: HubClient): Promise<string> {
  const { api: Notifications, reason } = notifications();
  if (!Notifications) return reason;
  for (const [id, actions] of Object.entries(CATEGORIES)) {
    await Notifications.setNotificationCategoryAsync(id, actions as any);
  }
  if (Platform.OS === "android") {
    await Notifications.setNotificationChannelAsync("guardian", { name: "Sentinel Guardian", importance: Notifications.AndroidImportance.HIGH });
  }
  const permission = await Notifications.requestPermissionsAsync();
  if (!permission.granted) return "Notifications are off for Sentinel in the phone's settings.";
  if (!Device.isDevice) return "Push needs a real phone (not a simulator); the app still updates while open.";
  try {
    const token = (await Notifications.getExpoPushTokenAsync()).data;
    const result = await client.setPushToken(token);
    return result.push_enabled_on_hub ? "" : "Push is off on the hub, so alerts appear while the app is open.";
  } catch (error) {
    return `Push could not be set up (${(error as Error).message}); the app still updates while open.`;
  }
}

/** Calls `listener` when a notification or one of its buttons is pressed; a no-op without notifications. */
export function onNotificationResponse(listener: (response: NotificationsModule.NotificationResponse) => void): { remove: () => void } {
  const { api: Notifications } = notifications();
  return Notifications ? Notifications.addNotificationResponseReceivedListener(listener) : { remove() {} };
}

const CATEGORY_FOR: Record<string, string> = { question: "guardian_question", alert: "guardian_alert", watch: "guardian_watch" };

/** A local notification for an item that arrived while the app is open. */
export async function notifyLocally(item: FeedItem): Promise<void> {
  const { api: Notifications } = notifications();
  if (!Notifications) return;
  const text = String(item.payload.text || item.payload.title || "").split("\n")[0];
  await Notifications.scheduleNotificationAsync({
    content: { title: itemTitle(item), body: text, categoryIdentifier: CATEGORY_FOR[item.kind], data: { seq: item.seq, item } },
    trigger: null,
  });
}

/** A button pressed on a notification: answer the question or act on the incident at the hub. */
export async function handleResponse(client: HubClient, response: NotificationsModule.NotificationResponse,
                                     open: (action: QuickAction) => void): Promise<void> {
  const { api: Notifications } = notifications();
  if (!Notifications) return;
  const data: any = response.notification.request.content.data || {};
  const button = response.actionIdentifier;
  const item: FeedItem = data.item || { seq: data.seq || 0, kind: data.kind || "", created_ms: 0, dedupe_key: "",
    payload: { incident_id: data.incident_id, question_id: data.question_id,
               quick_replies: CATEGORIES.guardian_question.map((a) => ({ id: a.identifier })),
               actions: ["expected", "false_alarm", "not_sure", "investigate", "show_cameras"] } };
  if (button === Notifications.DEFAULT_ACTION_IDENTIFIER) {
    open(item.payload.incident_id ? { type: "open", screen: "incident", incidentId: item.payload.incident_id } : { type: "open", screen: "cameras" });
    return;
  }
  const action = quickAction(item, button);
  if (!action) return;
  if (action.type === "answer") await client.answer(action.questionId, action.replyId);
  else if (action.type === "incident") await client.incidentAction(action.incidentId, action.action);
  else open(action);
}
