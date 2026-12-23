# NVR Export

Full-quality footage from your Wisenet NVR. Pick cameras and a time and get the
original recording (every frame, not re-encoded), saved in Home Assistant and
optionally uploaded to your own YouTube channel.

## First run

Open **NVR Export** from the sidebar. A short setup journey:

1. **Find your recorder.** Home Assistant's network is scanned for Wisenet devices; the NVR is marked *Best match*. You can also type its address.
2. **Sign in.** Use the recorder's web-page login. The add-on checks the login, finds the video port, lists the cameras and runs a real 4-second export.
3. **Name your cameras.** Optional, e.g. "Driveway". Names work everywhere: the panel, scripts and Assist.
4. **YouTube.** Optional; see below.

Reopen the setup any time with the ⚙ button in the panel.

## Getting a clip

1. Pick the **day**, the **time** (from → to) and/or a **length**. The end time follows the start time.
2. Tick one or more **cameras**. Ticked cameras show the *recorded* picture at your start time.
3. Press **Get clip**, check the start and end pictures, then **Download**.

Each clip starts 3 seconds early and ends 2 seconds late, so nothing at the edges is missed.
Clips are saved to **Media → nvr_clips** (`/share/nvr_clips`).

## Joining clips into one video

When someone passes several cameras, you can turn the clips into one video:

1. Press **Join clips** above the list and tick the clips. They're put in time order.
2. Press **Join**. It takes a few minutes, depending on the length and your machine.
3. Play it. If YouTube is connected, **Send to YouTube** uploads it. Nothing uploads by itself.

The camera and a running clock are shown in a strip below the picture, so nothing in the footage is covered.
A short card marks any jump in time. Cameras record in different sizes and formats, so a joined video has to
be re-encoded. Your original clips aren't changed: keep them if you need evidence.

Other tools on your Home Assistant can ask for one too, with cameras and times in the order you want them:

```
POST http://<your slug>-nvr-export:8099/api/join
{"title": "Optional", "clips": [
  {"camera": "1", "start": "2026-01-31 18:05:10", "end": "2026-01-31 18:05:30"},
  {"camera": "Driveway", "start": "2026-01-31 18:05:28", "end": "2026-01-31 18:05:50", "text": "Optional caption"}]}
```

`GET /api/jobs` shows its progress. The limit is 30 clips and 10 minutes.

## YouTube

You need your own (free) Google Cloud app. The panel guides you with direct links:
create a project → enable *YouTube Data API v3* → *Google Auth Platform*: app name, External →
**Publish app** (otherwise Google signs you out every 7 days) → create a client of type
**TVs and Limited Input devices** → paste the Client ID and secret → enter the code at google.com/device.

Google only allows **private** uploads from apps it hasn't audited, and about **6 uploads a day**.

## Automations, scripts and dashboard buttons

```yaml
action: hassio.addon_stdin
data:
  addon: <your slug>_nvr_export   # see the add-on page's address
  input:
    cameras: "Driveway, Front door"
    start: "yesterday 18:05"
    duration: "5m"        # or end: "18:12"
    upload: true
```

The add-on fires `nvr_export_done` (with `title` and `message`) when a clip is finished.

## Options

| Option | |
|---|---|
| `keep_days` | Delete saved clips after this many days (0 keeps them). |
| `max_duration_minutes` | Longest clip allowed. |
| `youtube_upload` | Turn off to never upload. |
| `youtube_privacy` | `private` unless your Google app has been audited. |
| `youtube_playlist_id` | Add every upload to this playlist. |
| `notify_service` | Also send to e.g. `notify.mobile_app_my_phone`. |
| `timezone` | Leave empty to use Home Assistant's. |

The recorder login and YouTube keys are set in the panel and kept in the add-on's private data.

## Troubleshooting

- **"Quality check failed".** The clip came back with fewer frames than the camera records. It's kept in nvr_clips but not uploaded. Check the camera's recording settings; please open an issue with your recorder model.
- **About 1 frame a second on one camera.** That camera records key frames only outside events (recorder setting *Normal: I-Frame*). That's what's on the disk.
- **"No recording at …".** Nothing was recorded then (motion-only recording, or a gap).
