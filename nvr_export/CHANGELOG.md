# Changelog

## 1.2.0 (23 December 2026)

### New: one video from all your cameras

When someone passes several cameras, you no longer have to watch each clip separately. Pick the clips and
NVR Export makes them into one video.

- **In time order**, whichever cameras the clips came from.
- **Easy to follow:** the camera name and a running clock sit in a strip below the picture, so they never cover the footage.
- **Clear about gaps:** a short card, such as "About 4½ minutes later", marks each jump in time.
- **Your originals stay untouched.** Joining re-encodes the video, so keep the original clips if you need evidence.
- **Send to YouTube** uploads the joined video if you've connected YouTube. It never uploads by itself.
  This upload is new and hasn't been tried on a live channel yet, so please report any problems.

To use it, press **Join clips** above your list of clips, tick the ones you want and press **Join**.
The limit is 30 clips and 10 minutes of footage.

### Also new

- **Send to YouTube** on clips you've already saved.
- **For other tools:** `POST /api/join` makes a joined video from a list of cameras and times. See the Documentation tab.

### Fixed

- Clips from cameras that record only key frames in quiet scenes (H.264) could come out as a single still picture.
  Download those clips again to get the full video.
- Only one download runs on the recorder at a time, because some recorders refuse a second.

## 1.1.5 (12 December 2026)

First public version: full-quality downloads from Wisenet / Samsung recorders, several cameras at once,
guided setup, and optional private YouTube uploads.
