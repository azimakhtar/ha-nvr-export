<p align="center">
  <img src="nvr_export/icon.png" alt="" width="96">
</p>

<h1 align="center">NVR Export</h1>
<p align="center"><img src="https://img.shields.io/badge/status-in%20progress-orange" alt="Status: in progress"></p>
<p align="center"><b>A Home Assistant add-on that downloads footage from a Wisenet / Samsung NVR in full quality, and can upload it to YouTube for you.</b></p>

<p align="center">
  <a href="https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fazimakhtar%2Fha-nvr-export"><img src="https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg" alt="Add this repository to my Home Assistant"></a>
</p>

<p align="center"><sub>Or add it by hand: in Home Assistant go to <b>Settings → Add-ons → Add-on Store → ⋮ → Repositories</b>, paste the link below and press <b>Add</b>. Then refresh the store, find <b>NVR Export</b>, press <b>Install</b> and then <b>Start</b>, and open it from the sidebar.</sub></p>

```
https://github.com/azimakhtar/ha-nvr-export
```

<p align="center">
  <img src="docs/panel.png" alt="The NVR Export panel: pick a day, a time and how long, tick the cameras, and see the recorded picture before downloading" width="900">
</p>

---

## Why NVR Export

Once you've found something on your cameras, getting a proper copy off a Wisenet / Samsung NVR can be a pain:

- You need a Windows PC or Wisenet Viewer, a browser plugin and a lot of clicking.
- Some exported files won't play, even in VLC, and YouTube won't take them.
- Some tools give choppy video from high-resolution cameras, even though the recorder stored it smoothly.

> [!TIP]
> NVR Export is for downloading footage once you know the camera and the time.

## What it does

- Saves the original recording as an MP4, at full resolution and frame rate. Nothing is re-compressed (only a joined video is, and your originals stay as they are).
- Shows you the recorded picture at the time you picked, so you can check it's the right camera and moment before downloading.
- Downloads several cameras at once, for when someone walks from the drive camera to the front door camera.
- Joins clips from several cameras into one video, in order, with the camera and time shown below the picture.
- Uploads clips to your YouTube channel automatically as private videos, if you set that up.

<details>
<summary><b>Other bits</b></summary>

- Adds a few seconds before and after each clip, so nothing gets cut off.
- Checks each clip for missing video. A clip that fails is kept, but not uploaded.
- Finds your recorder on your network, tests your login and lets you name your cameras during setup.
- Works from the Home Assistant app on your phone, at home or away.
- Lets you play clips in the panel or download them to your phone or laptop.
- Usually downloads quicker than real time.
- Deletes old clips after 7 days, or keeps them as long as you choose.
- Can be started from Home Assistant scripts and automations, and sends a notification when a clip is ready.
- Runs on your own Home Assistant. Footage only leaves your home if you upload it to YouTube.

</details>

## How it works

<p align="center"><img src="docs/architecture.svg" alt="How NVR Export works: you pick cameras and a time in Home Assistant; the add-on downloads the full recording from the NVR, saves it as an MP4 without re-compressing it, checks it, keeps it in Home Assistant and can upload it to your YouTube channel" width="100%"></p>

1. **You pick** the cameras and the time in the panel.
2. **NVR Export downloads** that part of the recording from your NVR over your home network.
3. **It saves it as a standard MP4** on your Home Assistant box and checks it for missing video. The video isn't re-compressed, so it's the original recording, but it's tidied into a clean file that plays in VLC, on phones and on YouTube.
4. **Your clip is ready.** Play it in the panel, or download it: on the Home Assistant app it saves to your phone, on a laptop it saves to your laptop. If you chose YouTube, it's also uploaded as a private video and you get a notification with the link.

Everything runs on your own Home Assistant. Footage only leaves your home if you upload it to your own YouTube channel.

## Install

1. Press the **Add repository** button above. Or in Home Assistant go to
   **Settings → Add-ons → Add-on Store → ⋮ (top right) → Repositories**, paste
   `https://github.com/azimakhtar/ha-nvr-export` and press **Add**.
2. Find **NVR Export** in the store and press **Install**. The first install takes a few minutes (longer on a Raspberry Pi).
3. Press **Start**, switch on **Show in sidebar**, and open **NVR Export** from the sidebar.
4. Follow the setup:
   - **Find your recorder.** It searches your network and shows your NVR. You can also type its address.
   - **Sign in** with the username and password you use for the recorder's web page. It then tests the connection, including a short real download.
   - **Name your cameras and connect YouTube** (optional, see below). More places to send clips are coming soon.

<details>
<summary><b>Connect YouTube (optional, about 10 minutes, once)</b></summary>

Uploads go through your own free Google Cloud app, so nobody else's keys are involved. The panel walks you through it with direct links. In short:

1. **Create a project** at <https://console.cloud.google.com/projectcreate>.
2. **Turn on the YouTube Data API v3** for it.
3. In **Google Auth Platform**, press **Get started**: give it a name and your email, and choose **External**.
4. Under **Audience**, press **Publish app**. Without this, Google signs you out every 7 days. No review is needed for personal use.
5. Under **Clients**, create a client of type **TVs and Limited Input devices**, and copy its **Client ID** and **Client secret**.
6. Paste both into the panel and press **Connect YouTube**. Go to `google.com/device`, enter the code shown and sign in with the account that owns your channel. If Google says it hasn't verified the app, press **Continue**: it's your own app.

**Tip:** if your browser is signed in to several Google accounts, use a private window signed in only to your channel's account.

**Google's limits:** your uploads are **private** (you can change each video in YouTube Studio), and you get about **6 uploads a day**.

</details>

<details>
<summary><b>Use it from automations, scripts and dashboards</b></summary>

Send requests with Home Assistant's `hassio.addon_stdin` action. Your add-on's ID is in the address bar when you open its page (for example `a1b2c3d4_nvr_export`).

```yaml
action: hassio.addon_stdin
data:
  addon: a1b2c3d4_nvr_export        # your add-on's ID
  input:
    cameras: "Driveway, Front door"  # your names, numbers (2) or recorder names (CAM 02)
    start: "yesterday 18:05"         # or "18:05", "2026-12-11 18:05:30"
    duration: "5m"                   # or end: "18:12"
    upload: true                     # false = only save in Home Assistant
```

When a clip is ready, the add-on fires the event **`nvr_export_done`** (with `title` and `message`), so you can send it to your phone or start other automations.

Times are in your Home Assistant time zone. A time later than now (for example "23:30" in the morning) means yesterday.

</details>

## Which recorders work

| | |
|---|---|
| **Tested** | Hanwha Wisenet **XRN-1610S**, firmware 2.48 |
| **Likely to work** | Other Wisenet / Samsung NVRs (XRN, QRN, PRN, ARN series). The setup tests a real download, so you'll know straight away. |
| **Not supported** | Hikvision, Dahua, Reolink, Uniview and other brands. Wisenet cameras on their own: point it at the recorder. |
| **Home Assistant** | Home Assistant OS or Supervised (needed for add-ons), on a 64-bit PC or Raspberry Pi. |

Got it working on another model? Please [let us know](https://github.com/azimakhtar/ha-nvr-export/issues) with the model and firmware.

## What's new

<details>
<summary><b>1.2.1: complete clips from high-quality cameras</b> (December 2026)</summary>

Some recorders leave out a picture now and then while sending footage, even though it's saved on their disk, and the clip smears for a moment. NVR Export now spots the missing pictures, asks for them again and puts the originals back. If one can't be recovered, the clip tells you.

</details>

<details>
<summary><b>1.2.0: one video from all your cameras</b> (December 2026)</summary>

Someone walks past three cameras? You no longer have to watch three separate clips. Tick them, press **Join**, and get one video that follows what happened from start to finish.

<p align="center"><img src="docs/join.svg" alt="Clips from the driveway, front door and garden cameras become one video in time order, with a card saying about 4½ minutes later where time jumps" width="100%"></p>

- **In time order**, with the camera name and a running clock below the picture.
- **Clear about gaps:** a short card marks each jump in time.
- **Shareable:** play it, download it, or press **Send to YouTube** if you've connected your channel.
- **Your original clips stay untouched.**

</details>

NVR Export is in active development. See the [changelog](nvr_export/CHANGELOG.md) for every version, and [open an issue](https://github.com/azimakhtar/ha-nvr-export/issues) to suggest a feature.

## FAQ

**Do I have to change my camera or recorder settings?**
No. It only reads recordings and never changes your settings.

**Some clips from one camera jump about once a second.**
That camera is probably set to record only key frames outside events (recorder setting *Normal: I-Frame*). NVR Export downloads exactly what was recorded.

**How long does it take?**
Usually faster than real time. A 5-minute clip from a high-resolution camera takes a couple of minutes.

**Where are my clips?**
On your Home Assistant box, under **Media → nvr_clips**. Press **Download** next to a clip in the panel to save it to your phone or laptop. Clips are deleted after 7 days by default; you can change that in the add-on's settings (0 keeps them forever).

## Privacy

- Your recorder login and YouTube sign-in are stored only inside the add-on. They are included in Home Assistant backups, so keep your backups safe.
- The panel is only reachable through your Home Assistant login. The add-on opens no ports.
- It only talks to your recorder, Home Assistant and, if you set it up, YouTube.

## Disclaimer

NVR Export is an independent project, **not affiliated with or supported by Hanwha Vision**. Wisenet is a trademark of Hanwha Vision Co., Ltd. Hanwha doesn't publish how its export works, so a recorder update could change it. If that happens, the built-in check will tell you.

## License

[MIT](LICENSE)
