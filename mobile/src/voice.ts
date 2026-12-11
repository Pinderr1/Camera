// Optional voice. Spoken replies use the phone's own text-to-speech (expo-speech).
// Voice input uses the platform speech recognizer through expo-speech-recognition,
// which needs a development build (it is not in Expo Go). By default recognition is
// requested on-device only, so audio is not sent to Apple or Google; where the phone
// cannot recognize on-device, voice input stays off and the keyboard's own dictation
// or typing is the fallback. Voice never changes what the Guardian may do.

import { isRunningInExpoGo, requireOptionalNativeModule } from "expo";
import * as Speech from "expo-speech";

export type VoicePrefs = { speak_replies: boolean; language: string; voice: string; rate: number; on_device_recognition_only: boolean };

export const DEFAULT_VOICE: VoicePrefs = { speak_replies: false, language: "en-US", voice: "", rate: 1.0, on_device_recognition_only: true };

export function speak(text: string, prefs: VoicePrefs): void {
  if (!prefs.speak_replies || !text) return;
  Speech.stop();
  Speech.speak(text.replace(/•/g, ""), { language: prefs.language, voice: prefs.voice || undefined, rate: prefs.rate });
}

export async function voices(): Promise<{ identifier: string; name: string; language: string }[]> {
  try {
    return (await Speech.getAvailableVoicesAsync()).map((v) => ({ identifier: v.identifier, name: v.name, language: v.language }));
  } catch {
    return [];
  }
}

type Recognizer = { start: (onText: (text: string, final: boolean) => void, onEnd: (error?: string) => void) => Promise<string>; stop: () => void };

/** A speech recognizer, or null with the reason it is unavailable. */
export function recognizer(prefs: VoicePrefs): { recognizer: Recognizer | null; reason: string } {
  // Check for the native module before loading the package: its import calls requireNativeModule,
  // and when that fails during a render Metro reports the error as a crash instead of letting the
  // catch below see it. Expo Go has no ExpoSpeechRecognition; development builds do.
  if (!requireOptionalNativeModule("ExpoSpeechRecognition")) {
    return { recognizer: null, reason: isRunningInExpoGo()
      ? "Voice input isn't available in Expo Go. Type, or use the microphone on your phone's keyboard."
      : "Voice input isn't available in this build; type, or use the microphone on your phone's keyboard." };
  }
  let module: any;
  try {
    // eslint-disable-next-line @typescript-eslint/no-var-requires
    module = require("expo-speech-recognition");
  } catch {
    return { recognizer: null, reason: "Voice input needs the development build of the app; use the keyboard's microphone instead." };
  }
  const ExpoSpeechRecognitionModule = module?.ExpoSpeechRecognitionModule;
  if (!ExpoSpeechRecognitionModule) {
    return { recognizer: null, reason: "Voice input isn't available in this build; use the keyboard's microphone instead." };
  }
  const subscriptions: { remove: () => void }[] = [];
  return {
    reason: "",
    recognizer: {
      async start(onText, onEnd) {
        const permission = await ExpoSpeechRecognitionModule.requestPermissionsAsync();
        if (!permission.granted) return "Microphone permission was not given.";
        if (prefs.on_device_recognition_only && ExpoSpeechRecognitionModule.supportsOnDeviceRecognition
            && !ExpoSpeechRecognitionModule.supportsOnDeviceRecognition()) {
          return "This phone can't recognize speech on the device. Turn off \"on-device only\" in Settings to allow the phone's online recognizer.";
        }
        subscriptions.push(module.addSpeechRecognitionListener?.("result", (event: any) => onText(event.results?.[0]?.transcript || "", !!event.isFinal))
          ?? { remove() {} });
        subscriptions.push(module.addSpeechRecognitionListener?.("end", () => onEnd()) ?? { remove() {} });
        subscriptions.push(module.addSpeechRecognitionListener?.("error", (event: any) => onEnd(event.message || event.error)) ?? { remove() {} });
        ExpoSpeechRecognitionModule.start({ lang: prefs.language, interimResults: true, requiresOnDeviceRecognition: prefs.on_device_recognition_only,
                                            addsPunctuation: true, contextualStrings: ["Sentinel", "backyard", "driveway", "front door"] });
        return "";
      },
      stop() {
        ExpoSpeechRecognitionModule.stop();
        subscriptions.splice(0).forEach((subscription) => subscription.remove());
      },
    },
  };
}

/** "Sentinel, what's happening outside?" -> "what's happening outside?" */
export function stripWakeWord(text: string): string {
  return text.replace(/^\s*(hey |ok |okay )?sentinel[,:.!]?\s*/i, "").trim();
}
