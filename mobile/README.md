# Sentinel mobile app (Interactive Guardian)

An Expo / React Native app for Android and iOS. You talk with your Sentinel hub, see activity and incidents, answer the Guardian's questions, give feedback, and manage settings. The hub is always the source of truth: the app keeps only a cache for offline viewing, and its device token sits in the phone's secure storage.

The backend is documented in [docs/interactive.md](../docs/interactive.md), and the API in [docs/api.md](../docs/api.md#interactive-guardian-app).

## Status

The app targets **Expo SDK 57** (React Native 0.86, React 19.2), the SDK the App Store version of Expo Go opens (October 2026; SDK 58 is not in Expo Go on iOS yet). It has **not yet run on a phone**. What has been verified:
- `npm run typecheck` passes, and `npx expo export` bundles it for iOS and Android;
- the pure logic (`src/logic/feed.ts`) passes `npm test`, which runs `node --test` with nothing to install;
- every hub route the app uses is covered by `tests/test_sentinel_interactive.py`.

## Run it

1. On the hub, enable the brain and the app in the site config, then start Sentinel so the phone can reach it:

   ```json
   "brain": {"enabled": true},
   "interactive": {"enabled": true}
   ```

   ```powershell
   $env:PYTHONPATH='src'; $env:SENTINEL_API_TOKEN='<a long random value>'
   python -m sentinel serve --config <your config> --host 0.0.0.0 --port 8080
   ```

   Binding beyond `127.0.0.1` requires `SENTINEL_API_TOKEN` (the hub's own token, which the phone never sees).

2. Make the hub reachable from the phone **without exposing it to the internet**. Use the same Wi-Fi, or a VPN such as Tailscale or WireGuard. Never forward router ports.

3. Install and start the app:

   ```bash
   cd mobile
   npm install
   npx expo install --fix   # aligns package versions with the installed Expo SDK
   npx expo start           # scan the QR code with Expo Go, or press a / i for an emulator
   ```

   Expo Go is enough for the conversation, activity, settings and spoken replies. Where Expo Go lacks some of `expo-notifications`' native modules (Android Expo Go has no `ExpoTopicSubscriptionModule`), the app checks first and runs without notifications instead of crashing; Settings says so. **Voice input and remote push need a development build**: run `npx expo run:android` or `npx expo run:ios`, or use an EAS build.

4. Pair: create a code on the hub (`python -m sentinel.interactive pair --config <your config>`, or `POST /api/v1/app/pairing-codes` with the hub token), then type the hub address and the code into the app. A code works once, for 10 minutes.

## What's in it

| Screen | What it does |
| --- | --- |
| Guardian | The conversation, including the Guardian's questions with quick replies, suggestions, camera pictures and confirmations ("Save" / "Undo"). There is a microphone button, and spoken replies are optional. |
| Conversation AI | When the owner turns on DeepSeek on the hub, answers come from it through the hub (the key never reaches the phone); each answer says "answered with DeepSeek", a "Sentinel is checking…" bubble shows while it works, and Settings shows the mode, today's usage and what is shared. Without it, or when it is unavailable, the hub answers as before. |
| Activity | What's happening now, camera coverage ("AI monitoring verified on N of M cameras"), questions waiting, incidents with the Guardian's assessment and reasons, camera pictures (refreshed every 5 s while open), and temporary instructions with Cancel. |
| Incident | What was observed (and what was only inferred), why it was assessed that way, evidence (snapshot, clip), and the answer buttons: Expected visitors, Friends or family, False alarm, Not sure, Investigate, Real concern. |
| Settings | Guardian personality, quiet hours, alert sensitivity and arm mode (both ask you to confirm), voice, conversation memory and deletion, household members (consent withdrawal only), and unpairing. |

## Real-time updates and push

While the app is open, it long-polls `GET /api/v1/app/sync?after=N&wait=25`. It reconnects with back-off (1 s up to 60 s) and resumes from the last item it has, so nothing is missed or shown twice. Items that arrive while the app is open appear as local notifications with buttons.

Push while the app is closed goes through Expo's push service and is off unless you enable it on the hub (`"interactive": {"push": {"provider": "expo"}}`). By default the push text is minimal: no place, time, description or picture leaves the hub. The phone fetches the details over its own connection when you open the notification. Notification buttons (Yes, expected · Not expected · Not sure · False alarm · Investigate · Show cameras) call the hub with the phone's token, and the hub validates every action.

## Privacy and safety in the app

- The device token is kept in the Keychain or Keystore. Unpairing deletes it and the cache, and revoking the phone on the hub cuts it off at once.
- Camera pictures and clips are fetched with the token in a header, never in a URL.
- Voice recognition is on-device only by default. If you turn that off, the phone's online recognizer (Apple or Google) may receive the audio.
- The app cannot change rules, cameras, network or drone settings. It cannot command a drone or enroll anyone. A chat answer such as "they're my friends" marks one visit as expected and never makes anyone trusted.
