# Qubo Doorbell for Home Assistant (unofficial)

A custom Home Assistant integration for **Qubo video doorbells** (Hero Electronix), built on the
[qubopy](https://github.com/selvakk2k/qubopy) library. It gives you a real-time **doorbell ring**
sensor, **motion** events, and the **visitor snapshot** that Qubo uploads when someone rings.
It also exposes an on-demand **live camera** on the same device.

> **Unofficial.** Not affiliated with or endorsed by Qubo / Hero Electronix. It uses Qubo's cloud
> (REST + MQTT) via qubopy, so it can break if Qubo changes their service.

## Tested on

| Device | Model | Status |
|---|---|---|
| Qubo Video Doorbell Pro | HCD04C | ✅ ring, snapshot, motion photo & clip, events; live camera prototype verified on HA 2026.11.3 |

Other Qubo cameras/doorbells (HCD01, HCP, HCO series) may work for events; reports welcome.

## Requirements

- A Qubo account that signs in with **email + password**. Phone-number/OTP accounts only get a
  1-hour session from Qubo's cloud, which is not usable for 24/7. Workaround: create an email-based
  Qubo account and share the doorbell to it from the Qubo app.
- Home Assistant 2025.1 or newer.

## Installation

### HACS (custom repository)
1. HACS → ⋮ → **Custom repositories** → add `https://github.com/sathishj3257/ha-qubo-doorbell`, type **Integration**.
2. Install **Qubo Doorbell**, then restart Home Assistant.

### Manual
Copy `custom_components/qubo_doorbell` into your Home Assistant `config/custom_components/` folder and restart.

## Setup
Settings → Devices & services → **Add integration** → **Qubo Doorbell** → enter your Qubo email and password.
The session appears in the Qubo app under *Account → Logged-in devices* as **Home Assistant**; logging it out
there revokes access (Home Assistant will then ask you to sign in again).

## What you get (per doorbell)

| Entity | Description |
|---|---|
| `camera.<name>_live_stream` | On-demand cloud video, linked to the existing device; supports camera on/off |
| `binary_sensor.<name>_ring` | Turns **on for 15 s** when the button is pressed |
| `binary_sensor.<name>_motion` | Pulses on motion / person events (if enabled in the Qubo app) |
| `image.<name>_last_visitor` | Photo of the most recent visitor — downloaded and stored locally (`config/qubo_doorbell/`), so it survives link expiry and restarts until the next ring replaces it |
| `sensor.<name>_last_event` | The latest raw event (`service / event`) with parameters as attributes — handy for debugging |
| `sensor.<name>_snapshot_history` | Number of photos kept in the snapshot history; size, limit, folder, oldest/newest as attributes |

## Live video

Open the device's **Live stream** camera, or add a Picture Glance/Picture Entity
card with **Camera view: Live**. See
[`examples/doorbell_live_card.yaml`](examples/doorbell_live_card.yaml) for a card
with live video and the existing device entities. Replace the example IDs with
those on your device page; entity IDs depend on your area and device names.

Home Assistant opens an authenticated Qubo cloud RTSPS session using TCP and
serves video through its built-in `stream` integration. No go2rtc add-on or
public port forwarding is required. Opening a live card starts video; use a
static preview and tap to open the camera if you prefer viewing only on demand.
The preview is the **last visitor photo**, not a fresh live frame, and may be
unavailable until the first snapshot has been saved.

- Qubo's cloud relay permits one upstream consumer. Close live viewing in the
  Qubo app before opening Home Assistant. This is not a guaranteed 24/7 feed.
- Motion photos/clips are skipped while HA is starting or serving live video.
  If a motion capture is already running, retry live viewing after it finishes.
- Turn the camera **off**, then **on**, to stop the HA consumer and reconnect
  with a fresh URL. HA's stream worker also stops after its normal idle timeout.
- Cloud teardown is best effort: qubopy 0.2.0 returned `False` during the hardware
  probe, so a server-side stop acknowledgement is not guaranteed.
- Browser playback was verified on HCD04C / HA 2026.11.3. Audio, other models,
  prolonged viewing, and reopening after idle/URL expiry need hardware coverage.

See [validation details and remaining coverage](docs/live-stream-testing.md).

## Snapshot history (optional, off by default)

Settings → Devices & services → **Qubo Doorbell** → **Configure**:

| Option | Default | Meaning |
|---|---|---|
| Save snapshot history | off | Keep a copy of every visitor photo (ring and motion) |
| Folder name (inside Media) | `qubo_doorbell` | A single folder name under Home Assistant's media folder |
| Photo size limit (MB) | 100 | When photos grow past this, the **oldest photos are deleted automatically** |
| Also save motion / person photos | off | On motion/person alerts, grab one frame from the live stream (see below) |
| Minimum gap between motion photos (seconds) | 60 | At most one motion capture per this many seconds |
| Also save short video clips on motion / person | off | Record a clip from the same stream session |
| Clip length (seconds) | 15 | 5–60 |
| Video size limit (MB) | 500 | Separate cap for clips; oldest clips deleted first |

Photos and clips are saved as `media/<folder>/<YYYY-MM-DD>/<HH-MM-SS> <kind>.jpg` / `.mp4`, where kind is
`ring`, `motion` or `person`, and can be browsed and played in **Media → My media**.

**How motion photos work.** Qubo's motion/person alerts don't include a downloadable photo (only a file
path on the doorbell), so the integration briefly opens Qubo's cloud live stream, grabs one frame with
`ffmpeg` (≈ 5–10 s after the alert), and closes the stream. With clips enabled, the same session records
the clip (video copied without re-encoding, audio as AAC) and the photo is its first frame. It skips the grab during a ring (the ring
already gives a photo) and while the Qubo app was viewing in the last 30 s, because Qubo's cloud stream
allows only one viewer.

Every real-time event is also fired on the Home Assistant bus as **`qubo_event`**, so you can trigger
automations on anything the doorbell sends.

### Event sequence for one button press (HCD04C)

| Order | `service` | `event_name` | Notes |
|---|---|---|---|
| 1 | `call` | `incomingCall`, then `stateChanged` (`state: ringing`) | Call to the app starts |
| 2 | `doorbell` | `visitorAtDoor` | |
| 3 | `doorbell` | **`doorbellPressed`** | **The ring** — used by the Ring sensor |
| 4 | `recordingControl` | `stateChanged` (`cause: DOORBELL_PRESSED`) | Recording starts |
| 5 | `call` | `snapshotAvailable` | `parameters.snapshotUrl` = time-limited photo link |
| 6 | `call` | `missedCall`, then `stateChanged` (`state: idle`) | Nobody answered |

See [`examples/doorbell_ring_automation.yaml`](examples/doorbell_ring_automation.yaml) for a phone alert that
adds the visitor photo a few seconds later.

## Privacy & security
- Your Qubo email/password are stored in Home Assistant's config entry (like other cloud integrations) and are
  sent only to Qubo's servers by qubopy.
- The last visitor photo is saved in `config/qubo_doorbell/` (not in `www`, so it is not publicly served).
- Snapshot history (if enabled) goes into the media folder, which only signed-in Home Assistant users can open.
- Snapshot links are pre-signed, expiring URLs from Qubo's storage. Anyone holding a link can open it until it
  expires — don't post them publicly.
- The integration only subscribes to Qubo's `monitor` MQTT topics (no control channel).

## Not (yet) supported
- Continuous recording / guaranteed 24/7 live video.
- Answering / two-way talk.

## Credits
- [qubopy](https://github.com/selvakk2k/qubopy) by Selva Kumaran K (MIT) — does all the Qubo cloud work.

## License
MIT
