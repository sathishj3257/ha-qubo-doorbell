# Qubo Doorbell for Home Assistant (unofficial)

A custom Home Assistant integration for **Qubo video doorbells** (Hero Electronix), built on the
[qubopy](https://github.com/selvakk2k/qubopy) library. It gives you a real-time **doorbell ring**
sensor, **motion** events, and the **visitor snapshot** that Qubo uploads when someone rings.

> **Unofficial.** Not affiliated with or endorsed by Qubo / Hero Electronix. It uses Qubo's cloud
> (REST + MQTT) via qubopy, so it can break if Qubo changes their service.

## Tested on

| Device | Model | Status |
|---|---|---|
| Qubo Video Doorbell Pro | HCD04C | ✅ ring, snapshot, motion photo & clip, events |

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
| `binary_sensor.<name>_ring` | Turns **on for 15 s** when the button is pressed |
| `binary_sensor.<name>_motion` | Pulses on motion / person events (if enabled in the Qubo app) |
| `image.<name>_last_visitor` | Photo of the most recent visitor — downloaded and stored locally (`config/qubo_doorbell/`), so it survives link expiry and restarts until the next ring replaces it |
| `sensor.<name>_last_event` | The latest raw event (`service / event`) with parameters as attributes — handy for debugging |
| `sensor.<name>_snapshot_history` | Number of photos kept in the snapshot history; size, limit, folder, oldest/newest as attributes |
| `sensor.<name>_last_visitor` | Who was in the last motion photo: enrolled names, `person`, `nobody` (with the vision app), or Qubo's own label |
| `sensor.<name>_last_known_visitor` | The last enrolled person recognised at the door, with `seen_at` and the photo (vision app) |
| `sensor.<name>_<person>_last_seen` | One timestamp per enrolled person: when they were last recognised (vision app) |
| `select.<name>_photo_to_name` + `image.<name>_photo_to_name` | The last 10 motion/ring photos with a face (vision app); the image zooms in on the selected face |
| `text.<name>_name_for_last_photo` + `button.<name>_teach_face` | Type who it is and press the button to teach the vision app that face |

Plus the action `qubo_doorbell.start_live`: [live video](#live-video-on-a-small-screen) for a small screen.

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
| Discard clips where nothing moves | on | Drop a clip if nothing moves once the live video starts; the photo is still kept |
| Video size limit (MB) | 500 | Separate cap for clips; oldest clips deleted first |
| Qubo vision app address | empty | Turns on person detection / face recognition (see below), e.g. `http://local-qubo-vision:8099` |
| Don't save motion photos with no person in them | off | Needs the vision app |

Photos and clips are saved as `media/<folder>/<YYYY-MM-DD>/<HH-MM-SS> <kind>.jpg` / `.mp4`, where kind is
`ring`, `motion` or `person` (or what the vision app saw, see below), and can be browsed and played in **Media → My media**.

**How motion photos work.** Qubo's motion/person alerts don't include a downloadable photo (only a file
path on the doorbell), so the integration briefly opens Qubo's cloud live stream, grabs one frame with
`ffmpeg` (≈ 5–10 s after the alert), and closes the stream. With clips enabled, the same session records
the clip (video copied without re-encoding, audio as AAC) and the photo is its first frame. It skips the grab during a ring (the ring
already gives a photo) and while the Qubo app was viewing in the last 30 s, because Qubo's cloud stream
allows only one viewer.

**Why many clips look empty.** The cloud stream opens with one buffered frame from about the alert time,
then live video starts 1–4 s later. Someone walking past is often gone by then, so the clip shows an empty
doorway while the photo (that first frame) still caught them. On a day of HCD04C recordings 76 of 88 clips
had no movement at all, and the `motion`/`person` label didn't tell them apart. With *Discard clips where
nothing moves* on, those clips are dropped after a quick ffmpeg check and only the photo is saved.

## Live video on a small screen

The action `qubo_doorbell.start_live` turns the doorbell's live stream into Motion JPEG
(`multipart/x-mixed-replace`), which small devices such as an ESP32 with a display can show. It returns at
once, with a response:

```yaml
action: qubo_doorbell.start_live
data:
  seconds: 60          # 5-300, default 60
response_variable: video
# video.path -> /api/qubo_doorbell/live/<random token>, video.expires_in, video.seconds
```

| Field | Default | |
|---|---|---|
| `device` | the only camera | needed with more than one |
| `seconds` | 60 | the session ends after this |
| `quality` | `low` | `low` (480x640) or `high` (1312x2304) source stream; an open stream is used as it is |
| `width` / `height` | 172 / 252 | picture size, cropped from the centre |
| `jpeg_quality` | 85 | 1-100 |

- **The path is the key.** It works without a Home Assistant login, so anyone on your network who has it can
  watch until it ends. It is unguessable, new for every call, and allows one viewer (a reconnect replaces the
  old connection). The session also ends if nobody connects within 15 s or the viewer is gone for 5 s. A new
  call ends the previous session.
- **One stream, shared.** Qubo allows one viewer of the cloud stream. The integration holds it once and shares
  it between the live view and the motion photo / clip, which work during a live view too. A clip that joins
  an open stream has that stream's quality, and starts from its last keyframe (up to 3 s earlier).
- **The Qubo app wins.** If the stream breaks within 150 s it is not reopened (most likely you opened the
  app). A longer one has probably reached Qubo's session limit and is renewed. Starting a live view while you
  are already watching in the app may take the stream away from the app.
- The first picture takes a few seconds while Qubo's stream starts. Expect about 10 pictures per second.

[`examples/deskbuddy_live.yaml`](examples/deskbuddy_live.yaml) shows the whole doorbell flow: ring, live
video, then the visitor's photo and name.

## Person detection and household faces (optional)

Qubo's own `motion`/`person` labels are unreliable (many "person" photos show an empty corridor). The
optional **Qubo vision** app ([`vision_app/`](vision_app/)) checks each motion photo locally, with OpenCV and
models from OpenCV's model zoo (YOLOX-S for people, YuNet + SFace for faces; Apache-2.0/MIT). It runs on a
Raspberry Pi 4 in a few seconds per photo and nothing leaves your network.

1. Copy the `vision_app` folder to `/addons/qubo_vision` (shown as `/local_apps` in the SSH app) on your Home
   Assistant, then Settings → Apps → App store → ⋮ → Check for updates → **Qubo vision** → Install → Start.
2. In the integration options set *Qubo vision app address* to `http://local-qubo-vision:8099`.

Motion photos are then named by what is in them: `HH-MM-SS person.jpg`, `HH-MM-SS nobody.jpg`, or the names
of enrolled people (`HH-MM-SS Priya.jpg`). Every capture also fires **`qubo_doorbell_capture`** with
`label`, `person`, `person_count`, `names`, `unknown_faces`, and `photo` / `clip` paths
(`/media/local/...`, usable as `image:` in Companion app notifications).

**Teaching faces, the easiest way: the Qubo faces card.** Edit a dashboard → Add card → search **Qubo faces**.
It shows the last 10 faces as thumbnails; tap one, type the name (names already taught are suggested) and
press *Teach face*. The result is shown in the card. **Without the card:** on the doorbell's device page, pick a photo in *Photo to name* (the newest
is selected automatically; ring photos are checked too), check the zoomed face, type the name in *Name for
photo* and press *Teach face*. **Teaching faces from older photos:** pick a few saved photos where a household member's face is clear and call the action
`qubo_doorbell.enroll_face` with `name` and `photo` (path inside Media, e.g.
`qubo_doorbell/2026-12-05/10-09-12 person.jpg`). The photo is copied to `/share/qubo_vision/faces/<name>/`;
`qubo_doorbell.forget_face` deletes them again. Faces that match nobody are reported as `unknown` and never
stored. Doorbell faces are small and often look down, so the match cutoff is strict: expect many visits by
household members to be labelled just `person`, but a wrong name should be rare. Only enrol people who live
with you; the camera also sees neighbours and visitors, so check your local rules on recording them.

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
- The live view needs no login, only its short-lived random path, and is plain HTTP on your local network. Don't
  share the path.

## Not (yet) supported
- A live camera entity in the dashboard (live video is only offered through `start_live`, above).
- Answering / two-way talk.

## Credits
- [qubopy](https://github.com/selvakk2k/qubopy) by Selva Kumaran K (MIT) — does all the Qubo cloud work.

## License
MIT
