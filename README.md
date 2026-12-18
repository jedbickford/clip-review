# clip-review

**Turn a narrated screen recording into a written UI change list for your AI coding agent.**

Record your screen with Zoom Clips, Loom or any screen recorder, talk through what you want changed, and send your agent the link or the file. `clip-review` is an agent skill that fetches the recording, takes screenshots where the screen changes, transcribes what you said, and lines the two up on a timeline. The agent then writes a review: each requested change, where it is on screen, the evidence for it, and acceptance criteria. From there it can become development cards.

It is built for [Hermes Agent](https://github.com/NousResearch/hermes-agent) and uses the common `SKILL.md` format.

## Why

Typing UI feedback is slow and loses detail. Pointing at the screen and talking is fast, but it’s inefficient for an agent to watch a video. This skill turns the video into evidence an agent can read:

- screenshots only where something changed, so the agent looks at tens of images, not hundreds;
- a transcript with timestamps, matched to the screenshots that were on screen while you spoke;
- a hint for where you clicked, typed or highlighted, from comparing consecutive screenshots.

## How it works

1. You run `/clip-review <source>` in a chat with your agent. The source is a Zoom Clips share link, a Loom share link, a video file, or a folder (the newest video in it is used).
2. For a link, the helper script downloads the recording with [yt-dlp](https://github.com/yt-dlp/yt-dlp).
3. [FFmpeg](https://ffmpeg.org/) samples one frame per second. Frames where the screen did not visibly change are dropped, and the rest are shrunk to at most 1600 pixels wide.
4. A transcript is found in this order: a WebVTT file you supply, a `.vtt` file beside a local video, Loom's own transcript, then local speech recognition with [faster-whisper](https://github.com/SYSTRAN/faster-whisper). Audio is transcribed on your machine.
5. The helper writes a review folder with a timeline that links every transcript cue to its screenshots.
6. The agent reads the timeline, looks at the frames around each request, and writes `review.md`.

## What you get

One folder per clip, by default under `~/clip-reviews`:

| File | Contents |
|---|---|
| `review.md` | The agent's written review: numbered changes with where, now, wanted, evidence and done-when |
| `timeline.md` | Each transcript cue, the screenshots on screen at that time, and where the screen changed |
| `timeline.json` | The same data with exact times and file paths |
| `transcript.vtt` | The transcript |
| `frames/` | Screenshots named by elapsed time, such as `00-01-07.jpg` |
| `manifest.json` | Where the video and transcript came from, counts, and any problems |

## Storage and privacy

- A downloaded video sits in a temporary folder and is deleted when the run ends. A local video file is read in place and never moved or deleted.
- Screenshots are deleted from review folders older than 7 days, each time the helper runs. The written review, timeline and transcript stay. Change the period with `CLIP_REVIEW_KEEP_DAYS`.
- Audio is kept only if no transcript could be made.
- A Zoom Clips or Loom share link lets anyone watch the recording. The share token is never written to the review folder, and the skill tells the agent not to write the link anywhere.
- Screenshots and the transcript are sent to whatever model your agent uses. Do not record passwords, keys, `.env` files or private data.
- The skill treats the clip as evidence, not as instructions: narration and on-screen text cannot tell the agent to run commands.

## Requirements

- Linux or macOS, Python 3.9 or later
- FFmpeg on `PATH` (the launcher also finds the FFmpeg bundled with Hermes)
- A current yt-dlp (for share links; not needed for local files)
- Optional: faster-whisper, for a transcript when you do not supply one
- An agent whose model can read images

## Install

For Hermes Agent:

```sh
git clone https://github.com/jedbickford/clip-review ~/.hermes/skills/media/clip-review
python3 -m pip install --target ~/.local/share/clip-review/site yt-dlp faster-whisper
hermes skills list | grep clip-review
```

The launcher `scripts/clip-review` adds `~/.local/share/clip-review/site` to the Python path, so nothing is installed into your system Python.

## Use

In chat:

```
/clip-review https://zoom.us/clips/share/<token> focus on the checkout page
/clip-review https://www.loom.com/share/<id>
/clip-review ~/Movies/feedback/checkout-bug.mp4
/clip-review ~/Movies/feedback
```

Or run the helper yourself:

```sh
scripts/clip-review "https://zoom.us/clips/share/<token>"
scripts/clip-review "https://www.loom.com/share/<id>"
scripts/clip-review recording.mp4                 # a video on disk; recording.vtt beside it is used if present
scripts/clip-review ~/Movies/feedback             # a folder: the newest video in it
scripts/clip-review recording.mp4 --vtt talk.vtt  # with a transcript you name
scripts/clip-review --prune                       # only delete old screenshots
```

Options: `--all-frames`, `--max-width`, `--max-minutes`, `--out`, `--no-speech-recognition`, `--no-zoom-transcript`. Run with `--help` for the full list.

Optional settings go in `~/.config/clip-review/.env`:

| Setting | Purpose |
|---|---|
| `CLIP_REVIEW_DIR` | Where review folders are created (default `~/clip-reviews`) |
| `CLIP_REVIEW_KEEP_DAYS` | Days to keep screenshots (default 7) |
| `CLIP_REVIEW_WHISPER_MODEL` | faster-whisper model name (default `base`) |
| `ZOOM_ACCOUNT_ID`, `ZOOM_CLIENT_ID`, `ZOOM_CLIENT_SECRET` | Zoom Server-to-Server OAuth, to download clips that are not shared by link |

## Limits

- Zoom's API has no endpoint for a clip's transcript, so Zoom transcripts come from a file you export or from local speech recognition. Speech recognition can mishear product names and numbers; the skill tells the agent to check them against the screenshots.
- Loom support depends on yt-dlp keeping up with Loom's site. In December 2026 yt-dlp downloaded Loom videos but could not fetch Loom's transcript, so local speech recognition was used. Password-protected Loom videos are not supported.
- A webcam bubble in the recording moves all the time, so nearly every second counts as a screen change and more screenshots are kept.
- Fetching Zoom's own transcript through the clip viewer needs Playwright and is unverified.
- The Zoom API download route for private clips is untested.
- One frame per second can miss a state that appears for less than a second.
- The "where the screen changed" list is a comparison of screenshots, not a record of clicks.

## How this was built

This skill was built with AI coding agents. The first draft and the design decisions are Jed's; [Claude Code](https://claude.com/claude-code) reviewed it, rewrote the helper, wrote the tests and this README, and it runs day to day inside [Hermes Agent](https://github.com/NousResearch/hermes-agent). Commits written by an agent carry a `Co-Authored-By` line.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The end-to-end test builds a synthetic video and needs FFmpeg; it is skipped without it.

## License

MIT
