# Meeting Recorder

Local macOS meeting recorder:

1. watches for Google Meet, Teams, Zoom, Webex, or Whereby in browsers/apps, plus Slack huddles (see [Huddle Detection](#huddle-detection))
2. asks before recording
3. records the configured macOS audio input with `ffmpeg` as `.wav`, then archives finished recordings as verified lossless `.flac`
4. transcribes via **OpenRouter** (cloud; seconds per file) with automatic fallback to local `whisper` — in a separate process, so the watcher keeps listening (see [Background Transcription](#background-transcription))
5. optionally cleans the raw transcript into notes via OpenRouter (falling back to `claude -p`)

Neither pass uses `claude -p` as the speech recognizer. OpenRouter (or local Whisper) does the audio transcription; a second OpenRouter call does the cleanup/summary pass, with `claude -p` as its fallback.

## Huddle Detection

Meet, Zoom, Teams, Webex and Whereby are found from browser tabs or a running
process. **Slack huddles** show neither: they run inside the Slack desktop app,
and Slack is running all day whether or not you are in a call — so "is Slack in
`ps`" would mean recording continuously.

Instead, huddles are detected by asking **which process currently holds a
microphone input stream**, via the CoreAudio process-object API (macOS 14.4+).
That signal is true only during a call, and it gives both edges: when the huddle
ends Slack releases the mic and the normal end-of-meeting grace period stops the
recording, exactly as for a closed Meet tab.

Reading this only inspects audio bookkeeping — it opens no stream, so it needs
**no microphone permission**.

Inspect what the detector sees:

```sh
mrec mic-probe            # one shot
mrec mic-probe --watch    # poll until interrupted
```

Two design points worth knowing:

- **It is an allowlist** (Slack, Discord, FaceTime). Treating *any* mic use as a
  meeting would start recording whenever you dictate a message or open Voice
  Memos. For an always-on recorder, a missed huddle is a cheaper mistake than an
  unexpected recording. Add apps to `MIC_HINTS` in `meeting_recorder.py`.
- **Our own capture is excluded.** While recording, `ffmpeg`/`sck-recorder` hold
  the mic themselves; counting them would make the recorder detect itself and
  never stop. Excluded via `MIC_SELF_PROCESSES`.

Disable it entirely:

```sh
export MEETING_RECORDER_MIC_DETECT=0
```

The probe reports the process on the mic *and the app it belongs to*: Slack and
WebKit browsers hold the mic from helper processes (`Slack Helper (Renderer)`,
`com.apple.WebKit.GPU`) whose parent is launchd, so the executable name alone
never says whose call it is. The app column comes from macOS's own
responsible-process bookkeeping — the same attribution TCC uses.

### Keeping a browser meeting recording until it ends

Once a recording has started from a browser tab, the tab list is no longer the
only thing keeping it alive. Tab detection is only as good as the browser's
view of its own windows at that instant, and that view has holes: the
accessibility walk that reads DuckDuckGo's tab strip trips when a window
changes under it (a popover closing, a second window opening), and a scripting
call can time out while the call is chewing the CPU. Each hole used to look
like the meeting ending: after `MEETING_RECORDER_END_GRACE_SECONDS` the
recording was cut and transcribed mid-call, then offered again as a "new
meeting" the moment the tabs came back — the 2026-09-08 standup was split
in two this way, with nothing in the log to say why.

So while recording, the meeting counts as still on if **either** a detector
sees it **or the browser it was found in still holds the microphone**. A
browser in a call holds the mic for as long as the call lasts and releases it
when you leave, so the recording ends when the meeting does, not when the tab
strip blinks. The log says which signal is carrying the recording whenever
that changes (`meeting tab not visible (DuckDuckGo: 1 window, 2 tabs) but
DuckDuckGo holds the mic; keeping the recording`).

This only ever *continues* a recording. Browsers stay out of `MIC_HINTS`, so a
browser on the mic — dictation, a voice note — never starts one. It follows
`MEETING_RECORDER_MIC_DETECT` like the rest of the mic signal.

### Known limitation

If an app releases the input stream while you are **muted**, a long muted
stretch looks like the call ended and the recording stops after the grace
period. For Slack this has not been confirmed either way — use `mrec mic-probe
--watch`, join a huddle and toggle mute to check. For a browser meeting it only
matters while the tab is *also* out of view, since a visible tab keeps the
recording going on its own. If it turns out an app does release on mute, the
fix is to hold the "in a meeting" state for a longer grace period on the mic
signal specifically.

## Commands

```sh
~/code/meeting-recorder/mrec doctor
~/code/meeting-recorder/mrec mic-probe
~/code/meeting-recorder/mrec engine
~/code/meeting-recorder/mrec watch
~/code/meeting-recorder/mrec record test-meeting
~/code/meeting-recorder/mrec record-start menubar-manual
~/code/meeting-recorder/mrec record-stop
~/code/meeting-recorder/mrec open-transcript
~/code/meeting-recorder/mrec transcribe ~/Meetings/Recordings/example.m4a
~/code/meeting-recorder/mrec install-app
~/code/meeting-recorder/mrec build-recorder
```

Recordings and transcripts are written under:

```sh
~/Meetings/Recordings
```

Logs are written to:

```sh
~/Library/Logs/meeting-recorder.log
```

## Background Transcription

Recording and transcription are independent. When a meeting ends the watcher hands
the audio to a **detached transcription process** and goes straight back to
detecting meetings, so a call that starts while the last one is still transcribing
is recorded normally.

This used to be inline, and the cost was invisible: the watch loop simply did not
poll for the whole transcription. On 2026-08-12 an exhausted OpenRouter balance
dropped a 22-minute meeting onto local Whisper and the recorder was deaf for **76
minutes** — anything starting in that window was never recorded, with nothing in
the log to say so.

Transcriptions are **queued, not parallel**: one runs at a time
(`MEETING_RECORDER_TRANSCRIBE_CONCURRENCY`, default `1`), because two local
Whisper runs on the same machine finish later than the same two in sequence.
Recording is never queued behind anything. Jobs run niced
(`MEETING_RECORDER_TRANSCRIBE_NICE`, default `10`) so a CPU-bound Whisper run
yields to live capture. If you transcribe on OpenRouter — network-bound, not
CPU-bound — raising concurrency drains a backlog faster.

Both `mrec status` and the menu bar list in-flight jobs, so "still transcribing" is
visible while a new meeting records:

```sh
$ mrec status
com.nsorros.meeting-recorder: running
transcribing: 2026-08-12_15-01_Addgene-catch-up (pid 4242)
queued: 2026-08-12_16-30_Standup (pid 4310)
```

A job that fails (or a queue that times out after
`MEETING_RECORDER_TRANSCRIBE_QUEUE_TIMEOUT`, default 6h) alerts and leaves the
audio in place; transcribe it later with `mrec transcribe <audio>`. Set
`MEETING_RECORDER_ASYNC_TRANSCRIBE=0` to go back to blocking transcription.

## Transcription Engine

Transcription defaults to **OpenRouter** (`google/gemini-2.5-flash`): the recording is
transcoded to 16 kHz mono mp3, chunked, and transcribed in seconds for roughly
$0.12 per hour of audio (`google/gemini-2.5-flash-lite` is ~$0.035/hr). It falls
back to **local Whisper** automatically when there is no API key, no network, no
credits, or any request error — so a run never depends on connectivity.

```sh
# engine: "openrouter" (default) or "whisper" to force local-only
export MEETING_RECORDER_TRANSCRIBE_ENGINE=openrouter
export MEETING_RECORDER_OPENROUTER_MODEL=google/gemini-2.5-flash
# provide the key directly...
export MEETING_RECORDER_OPENROUTER_API_KEY=sk-or-v1-...
# ...or point at a dotenv file to read OPENROUTER_API_KEY from (e.g. the recorder’s private config)
export MEETING_RECORDER_OPENROUTER_ENV_FILE=~/.config/meeting-recorder/.env
```

The background watcher does not inherit your shell environment: `mrec start` bakes
`MEETING_RECORDER_TRANSCRIBE_ENGINE`, `MEETING_RECORDER_OPENROUTER_ENV_FILE` and
`MEETING_RECORDER_OPENROUTER_MODEL` into the LaunchAgent plist, so export them
before running it (and run it again after changing them). The **key itself is never
written to the plist** — that file is world-readable, so point at an env file
instead.

The plist only reaches the daemon, though, and the menu bar is a separate process
that inherits nothing. So those same three settings are also mirrored to
`~/.local/state/meeting-recorder/config.json` — written by `mrec start` and by the
watcher on every startup — and read back whenever the environment does not supply
them. Without it the menu bar resolved no key and cried `no OpenRouter API key`
while the daemon was happily transcribing on Gemini. An env var always wins over
the file; the key is never written there either.

The same file records the daemon's `PATH`, for the same reason. SwiftBar and xbar
launch their plugins with a bare `/usr/bin:/bin:/usr/sbin:/sbin` that misses
Homebrew, so `ffmpeg` looks missing and the engine check predicts Whisper — again
while the daemon is doing nothing of the sort. The recorded PATH is appended to
(never allowed to override) the running process's own.

### Which engine will actually run

Because the fallback is silent, a dead API key or an empty balance shows up only
as slower, worse transcripts. `mrec engine` answers the question up front — it
walks the same chain as a real run (engine setting → key → credits) and reports
what would happen now, exiting non-zero on a downgrade or a low balance:

```sh
$ mrec engine
next transcription: openrouter:google/gemini-2.5-flash  [key present, credits available]
openrouter credits: $7.33 left of $130.00 (~61h of audio)
```

Once the balance hits zero OpenRouter returns HTTP 402 and every recording falls
back to local Whisper, so `mrec engine` warns below
`MEETING_RECORDER_LOW_CREDIT_USD` (default `$2`) while there is still time to top
up. The same line appears in `mrec doctor` and in the menu bar, which reads a
cached balance (`--max-age`) rather than calling the API every refresh.

A **silence guard** aborts transcription with an actionable error when a recording
is digital silence (mean ≤ `MEETING_RECORDER_SILENCE_DB`, default `-80` dBFS) —
the usual cause is the system output device being reset away from the
Multi-Output/BlackHole loopback after a reboot, so nothing reaches the recorder.
Set `MEETING_RECORDER_SILENCE_DB=` (empty) to disable the check.

### Where the OpenRouter money goes

Each OpenRouter transcription call is billed a real amount, and the account's
balance is shared with other tools (the ant app). To make spend attributable,
every transcription call is logged to a local SQLite ledger
(`~/.local/state/meeting-recorder/openrouter-costs.db`) with the cost OpenRouter
actually charged — we send `usage: {include: true}` and record the returned
`usage.cost`, so the numbers reconcile against the dashboard rather than
estimating from a price list. `mrec costs` reports the trailing window:

```sh
$ mrec costs
OpenRouter spend (meeting-recorder, last 24h): $0.1840 over 6 call(s)
  google/gemini-2.5-flash: $0.1840  (6 calls, 214,300 tokens)
```

`--hours N` widens the window and `--json` emits the same figures for the menu
bar, which merges this ledger with the ant app's own `llm_calls` to show where
the account's OpenRouter costs came from in the last 24h. Logging is best-effort:
a ledger write never blocks or fails a transcription.

## Audio Setup

There are two capture backends, selected by `MEETING_RECORDER_CAPTURE_BACKEND` (default `auto`):

### ScreenCaptureKit (default, recommended)

`auto` captures **system audio + microphone** through ScreenCaptureKit — a native macOS API. There is **nothing to install**: no BlackHole, no Aggregate/Multi-Output device, and no default-output setting that a reboot can silently reset to plain speakers. This is how Notion/Granola capture meetings.

The only prerequisite is a one-time permission grant. Build the helper and grant permission once:

```sh
mrec build-recorder
# then: System Settings > Privacy & Security > Screen Recording > enable the app that runs mrec
```

The two sources are recorded to separate WAVs and mixed to a single mono file with ffmpeg when the meeting ends. Set `MEETING_RECORDER_SCK_NO_MIC=1` to capture system audio only. If the helper can't build or permission isn't granted, `auto` transparently falls back to the ffmpeg path below (force it with `MEETING_RECORDER_CAPTURE_BACKEND=ffmpeg`, or require ScreenCaptureKit with `screencapturekit`).

### ffmpeg + BlackHole loopback (fallback, portable)

For "whatever goes into my ears and into the meeting" via ffmpeg, macOS needs a loopback or aggregate input device. The usual setup is:

1. Install BlackHole 2ch.
2. Open Audio MIDI Setup.
3. Create an Aggregate Device containing your microphone and BlackHole.
4. Route meeting output to BlackHole, or use a Multi-Output Device if you also want to hear it.
5. Run `mrec doctor` and set the detected device:

```sh
export MEETING_RECORDER_AUDIO_DEVICE="BlackHole 2ch"
```

You can also use the AVFoundation input index shown by `mrec doctor`, for example:

```sh
export MEETING_RECORDER_AUDIO_DEVICE="1"
```

If `ffmpeg` cannot see any audio devices, grant microphone permission to your terminal app in System Settings.

## Cleanup

Turning the raw transcript into attributed notes is a second LLM pass. By
default it runs on **OpenRouter** (`google/gemini-2.5-flash`) — the same account
and client used for transcription — at roughly **$0.02 per meeting** (~$1.30/month
at ~60 meetings). It used to run through `claude -p`, which is free against a
Claude subscription but spends that subscription's usage allowance; moving the
pass to OpenRouter buys the allowance back for a small, visible dollar cost.

`claude -p` remains the automatic fallback: if OpenRouter has no key, no credit,
or fails, cleanup falls back to it exactly as transcription falls back to local
Whisper. Cleanup spend is recorded in the same ledger as transcription and shows
up under `mrec costs` as `kind=cleanup`.

Force the old behaviour:

```sh
export MEETING_RECORDER_CLEANUP_ENGINE=claude
```

Pick a different OpenRouter model for the cleanup pass:

```sh
export MEETING_RECORDER_OPENROUTER_CLEANUP_MODEL=google/gemini-2.5-flash-lite
```

Disable cleanup entirely and keep the raw transcript wrapped in markdown:

```sh
export MEETING_RECORDER_DISABLE_CLAUDE=1
```

Choose a Claude model for the fallback path:

```sh
export MEETING_RECORDER_CLAUDE_MODEL=sonnet
```

### Short-output guard

Gemini Flash intermittently returns an *aborted* generation — a few hundred bytes
with `finish_reason: "stop"` and no usage block, so nothing about the response
says "error". Observed live: three identical requests returned 18 chars, then
28272, then 28272. Because the cleanup prompt asks for the whole transcript back
as attributed turns, a good result is roughly as long as its input, so any
response shorter than 40% of the transcript is treated as a failed generation and
retried (then falls back to `claude -p`). Tune with:

```sh
export MEETING_RECORDER_CLEANUP_MIN_OUTPUT_RATIO=0.4
```

Without this guard the truncated response overwrites your notes and looks like a
successful run.

## Reading Transcripts

```sh
mrec open-transcript                    # the newest meeting
mrec open-transcript path/to/x.meeting.md
mrec rerun-cleanup                      # retry Claude cleanup for the newest meeting
mrec rerun-cleanup path/to/x.meeting.md --open
```

Opens the meeting rendered in your **browser** — the notes/summary first, then the
full transcript below, with a jump link between them. Where the cleanup wrote a
separate `<stem>-cleaned.md` that speaker-attributed version is used; otherwise the
raw `<stem>.txt` is shown as prose.

Rendered pages include a **Rerun cleanup** button. `open-transcript` serves the
page from a small localhost server (`127.0.0.1`, started on demand, exits itself
after a few idle hours), so the button retries only the Claude cleanup pass
against the existing raw transcript, streams its progress into the page, and
reloads with the fresh notes when it finishes. If Claude is still unavailable or
rate limited, the current notes are left untouched and the failure is written to
the meeting's `.claude.log`. If the server can't start, the page falls back to a
plain `file://` document whose button is a clickable `.command` instead.

This exists because `open`-ing a `.md` hands it to whichever app has claimed
markdown on your Mac — typically an *editor* (VS Code), which is the wrong tool for
reading a 30 KB transcript. Rendering is done with the `markdown` module, falling
back to `pandoc`, then to preformatted text. Pages are written to
`~/.local/state/meeting-recorder/rendered/` and are safe to delete.

## Speaker Labels

The cleanup pass attributes each turn to a speaker and adds a **Speakers legend**
at the top of the notes. With no acoustic diarization it infers speakers from
turn-taking and content — using real names when they are clearly identifiable and
consistent role labels (`Speaker 1 (host)`, `Speaker 2 (client)`) otherwise. This
is a best-supported reading, not ground truth.

For true per-person acoustic diarization (like Google Meet / Gemini), enable the
optional [whisperx](https://github.com/m-bain/whisperX) path:

```sh
pipx install whisperx            # or: pip install whisperx
export HF_TOKEN=hf_...            # Hugging Face token
# Accept the model licenses once at:
#   huggingface.co/pyannote/speaker-diarization-3.1
#   huggingface.co/pyannote/segmentation-3.0
export MEETING_RECORDER_DIARIZE=1
```

When enabled and available, whisperx produces a speaker-tagged transcript
(`[SPEAKER_00]` …) that is fed to the cleanup instead of the plain one. If
whisperx or the token is missing, the tool logs why and falls back to the plain
transcript — it never fails the run.

## Notification Logo

macOS locks `osascript` notifications to the generic script icon, so to show the
Meeting Recorder mic logo the tool builds a tiny native notifier app
(`notifier/main.swift`) that posts via the modern `UserNotifications` framework —
so the notification carries *its* bundle icon (the mic). Build it with:

```sh
~/code/meeting-recorder/mrec install-app
```

This compiles and ad-hoc-signs `~/Applications/Meeting Recorder Notifier.app`
(needs the Xcode command line tools — `xcode-select --install`; no Apple
Developer account required). `mrec start` builds it too. The first time, allow
"Meeting Recorder" once in **System Settings > Notifications**. If the app can't
be built, notifications fall back to `osascript` (reliable, generic icon); set
`MEETING_RECORDER_NO_LOGO=1` to force that path. Edit `assets/icon.svg` and rerun
`mrec install-app` to change the logo.

> The notifier is also published standalone at
> [github.com/nsorros/notifly](https://github.com/nsorros/notifly) — the same
> trick for giving *any* script's notifications a custom icon.

## Background Agent

After `mrec doctor` and `mrec record test` work:

```sh
~/code/meeting-recorder/mrec start
```

That installs a macOS LaunchAgent and starts the watcher immediately. It will also start automatically when you log in.

Check it:

```sh
~/code/meeting-recorder/mrec status
```

Stop it:

```sh
~/code/meeting-recorder/mrec stop
```

If you set environment variables such as `MEETING_RECORDER_AUDIO_DEVICE`, run `mrec start` again so the LaunchAgent plist is rewritten with the current values.

## Menu Bar

An xbar/SwiftBar-compatible menu plugin is included at:

```sh
~/code/meeting-recorder/menu-bar/meeting-recorder.1m.py
```

It is installed as:

```sh
~/Library/Application Support/xbar/plugins/meeting-recorder.1m.py
```

The menu shows:

- clock `Waiting`: watcher running, no meeting in progress
- filled record circle `Rec <elapsed>`: a recording is running — with a `⧗` suffix when a transcription is also running behind it
- `Transcribing 63%`: transcribing a finished meeting, with a line per in-flight job (`⏳ Transcribing: <meeting>`, `⏸ Queued for transcription: <meeting>`)
- waveform-slash `Off`: watcher stopped
- **live progress** under each running job — the engine actually doing it, a bar, and a wall-clock estimate (`local whisper (turbo) · ▮▮▮▮▮▮▯▯▯▯ 63% · ~26m left`). See [Transcription Progress](#transcription-progress)
- **which engine the next transcription will use**, plus the OpenRouter balance (`Next transcription: gemini-2.5-flash · $7.33 left`), turning red when it has degraded to Whisper or the balance is nearly out
- the **last recording** and **last transcript**, each with their age and a one-click action to play / open them

The plugin polls once a minute, but the watcher also nudges it to re-run the
instant the state changes (via SwiftBar's `refreshplugin` URL scheme), so the
title flips between `Rec` / `Transcribing…` / `Listening` immediately rather than
trailing the real state by up to a poll. Best-effort — disable with
`MEETING_RECORDER_MENUBAR_REFRESH=0`.

### Transcription Progress

An hour of audio takes local Whisper more than an hour on this machine, and for
all of it the menu bar used to say only `Transcribing…` — no way to tell a slow
job from a wedged one. Each job now publishes its position into its own job file
under `~/.local/state/meeting-recorder/transcribe-jobs/<pid>`, which is what the
menu bar renders:

- **Whisper** prints one line per decoded segment (`[00:12.000 --> 00:15.480] …`).
  We read its output as it is produced instead of collecting it at the end, and
  the end timestamp of the newest segment divided by the audio duration is the
  progress. (A side effect worth having: `whisper.log` is now written as the run
  goes, so a job killed mid-flight still leaves its log behind.)
- **OpenRouter** reports at chunk boundaries — with the default chunk size, an
  update every few minutes.

Two things to know about the numbers. Progress is capped at **99%**: Whisper
reaches its last segment well before it has written its output files, and a menu
bar parked at 100% reads as a hung job. And the ETA is measured from the first
segment onwards, not from the start of the run — Whisper spends its first ~45s
loading the model without decoding anything, and counting that made a 45-second
clip's first estimate read twelve minutes.

Each job also publishes **which engine is actually running it**, which is not
always the one `mrec engine` planned: a job that starts on OpenRouter and falls
back to local Whisper mid-run (a DNS failure did exactly that on 2026-08-25) used
to leave the menu naming an engine that was not running, for the next hour. The
plan line is now labelled `Next transcription:` and the running engine appears
under the job itself.

When a transcript is ready, a popup announces it (`Transcript ready for "<meeting
name>".`) with an **Open transcript** button — the same action as the menu bar's
"Open transcript" item — and a default **Dismiss**. It auto-dismisses after 30s,
so a headless daemon never hangs on it.

Menu actions:

- start/stop the login watcher
- start a manual recording
- stop the manual recording and transcribe it
- play the last recording / open the last transcript (rendered in the browser)
- open recordings
- open logs
- run doctor

## Meeting Names

Recordings are named after the meeting, best effort, in this order:

1. **Calendar** — the Google Calendar event happening right now, via the `gog`
   CLI. This gives the real human title (`Danil / Nick - 1 on 1`) instead of the
   generic tab (`Meet - abc-defg-hij`). A video event whose Meet room code matches
   an open tab wins; otherwise any event with a video link, otherwise the
   most-recently-started event overlapping now (with a few minutes' grace so
   joining early or tripping late still matches). Both of Nick's orgs (mantis +
   finant) are consulted by default.
2. **Tab title** — the browser tab title with platform noise, unread badges and
   Meet room codes stripped (`Weekly Sync | Google Meet` → `Weekly Sync`).
3. **Platform label** — `Google Meet` / `Zoom` / … when nothing better is known.

The lookup is best effort and never blocks recording for long: if `gog` is
missing, offline, or slow (past `MEETING_RECORDER_CALENDAR_TIMEOUT`), it silently
falls back to the tab title. Set `MEETING_RECORDER_CALENDAR=0` to skip the
calendar step entirely.

## Who Was In The Room

The calendar was always asked what a meeting was *called*, and the guest list was
thrown away with the rest of the reply. It is kept now, because it is the one thing
that lets the cleanup put names to voices: a transcript has no idea who is speaking,
but an invite says who was asked.

When a recording starts, the matched event is trimmed to what is worth keeping
forever — title, times, agenda, Meet link, and every guest — and written beside the
audio as `<stem>.event.json`. It is written **then**, not later: the calendar is only
ever asked what is happening *now*, and an hour after the meeting the answer has moved
on. A calendar entry is also edited and eventually deleted, while a recording is not,
so what the invite said at the moment of recording is the version that survives.

A guest with no `displayName` gets a name inferred from their address
(`persefoni@finant.ai` → *Persefoni*), and that inference is **labelled as one**
everywhere it travels.

### What the cleanup is told

The roster goes into the cleanup prompt as evidence, never as an answer key. The
failure being guarded against is the confident one: hand a model six names and a
six-voice transcript and it will pair them off, and the result reads exactly like
knowledge. So the block says what the roster is (who was *invited* — someone on it may
never speak, someone not on it may be in the room), marks which names are our guesses
off an address, names the laptop's owner, and asks the Speakers legend to say what each
mapping rests on and to list anyone invited who was never heard.

**Declined invitations are dropped before the prompt sees them.** Someone who said no
is precisely the name a model would otherwise hang a spare voice on. Guests who never
answered are kept — turning up without replying is the ordinary case.

None of this is load-bearing. A recording with no matching event produces the prompt
exactly as it was before rosters existed: no empty heading, no instruction about a list
that is not there.

### The archive

```sh
mrec backfill-events            # ask the calendar about past recordings, cache the answers
mrec backfill-events --force    # re-ask even where a sidecar already exists
mrec rerun-cleanup <notes.md>   # rebuild notes — now with the roster attached
```

The timestamp in a recording's filename is enough to go back and ask, and `backfill-events`
does that for the whole archive, oldest first, skipping anything already answered. It
scores candidates the way live naming does, except that the winning signal live — a Meet
room code open in a browser tab — no longer exists, so the recording's own slug decides
instead.

A **miss is deliberately not cached**. "Nothing was scheduled" and "the network was down"
both arrive as no answer, and writing the second one down would make a passing failure
permanent. Callers that cannot afford a network round trip per recording (the meetings
app listing the whole archive) pass `lookup=False` and read only what is already there.

Rerunning cleanup looks the roster up the same way, which is what lets an old recording
gain speaker names it never had.

## Configuration

Environment variables:

- `MEETING_RECORDER_CAPTURE_BACKEND`: `auto` (default — ScreenCaptureKit system+mic capture, falling back to ffmpeg if it can't build/run), `screencapturekit`/`sck` (force ScreenCaptureKit, error instead of falling back), or `ffmpeg` (force the legacy loopback path).
- `MEETING_RECORDER_SCK_NO_MIC`: set to `1` to capture system audio only in the ScreenCaptureKit path (skip the microphone).
- `MEETING_RECORDER_SCK_BIN`: path to the compiled `sck-recorder` helper. Default: `bin/sck-recorder` next to the script (built on demand).
- `MEETING_RECORDER_AUDIO_DEVICE`: AVFoundation audio index or name (ffmpeg backend only). Default: auto — a loopback/aggregate device (BlackHole, Aggregate, Loopback, …) if one is present, otherwise index `0`. Prefer a **name** over an index: AVFoundation indices are not stable across reboots/device changes, so `0` can silently become a webcam mic instead of your built-in mic.
- `MEETING_RECORDER_SAMPLE_RATE`: output WAV sample rate. Default: `48000`.
- `MEETING_RECORDER_AUDIO_SYNC`: keep recordings at real-time length. Default: `1`. ffmpeg's avfoundation capture under-delivers samples (~12% even on a bare mic, worse under load), which time-compresses audio and drifts timestamps; this pads genuine capture gaps with silence via wall-clock timestamps + async resampling. Set to `0` to disable.
- `MEETING_RECORDER_ALLOW_MIC_ONLY`: set to `1` to silence the warning shown when recording a plain microphone instead of a loopback device.
- `MEETING_RECORDER_DIR`: output directory. Default: `~/Meetings/Recordings`.
- `MEETING_RECORDER_LOG`: log path. Default: `~/Library/Logs/meeting-recorder.log`.
- `MEETING_RECORDER_TRANSCRIBE_ENGINE`: `openrouter` (default) or `whisper` (force local-only). OpenRouter falls back to Whisper on any key/network/credit/API error.
- `MEETING_RECORDER_OPENROUTER_MODEL`: OpenRouter audio model. Default: `google/gemini-2.5-flash` (try `google/gemini-2.5-flash-lite` for ~3× cheaper).
- `MEETING_RECORDER_OPENROUTER_API_KEY` / `OPENROUTER_API_KEY`: the key. If neither is set, `MEETING_RECORDER_OPENROUTER_ENV_FILE` is read.
- `MEETING_RECORDER_OPENROUTER_ENV_FILE`: optional dotenv file to read `OPENROUTER_API_KEY` from (e.g. `~/.config/meeting-recorder/.env`).
- `MEETING_RECORDER_LOW_CREDIT_USD`: warn in `mrec engine` / `doctor` / the menu bar when the OpenRouter balance drops below this. At `$0` the API returns 402 and every transcription silently falls back to Whisper. Default: `2`. Set to `0` to disable.
- `MEETING_RECORDER_OPENROUTER_CREDITS_TIMEOUT`: timeout for the `/credits` balance check. Default: `10`s.
- `MEETING_RECORDER_OPENROUTER_CHUNK_SECONDS`: audio chunk length sent per request. Default: `600`.
- `MEETING_RECORDER_OPENROUTER_TIMEOUT` / `MEETING_RECORDER_OPENROUTER_MAX_RETRIES`: per-request timeout (`300`s) and retry count (`3`).
- `MEETING_RECORDER_OPENROUTER_PROMPT`: override the transcription instruction.
- `MEETING_RECORDER_SILENCE_DB`: mean dBFS at/below which a recording is treated as silent and transcription aborts with an actionable error. Default: `-80`. Empty disables.
- `MEETING_RECORDER_WHISPER_MODEL`: Whisper model (local engine / fallback). Default: `turbo`.
- `MEETING_RECORDER_LANGUAGE`: optional transcription language (both engines).
- `MEETING_RECORDER_CONDITION_ON_PREVIOUS_TEXT`: `True`/`False`. Default: `False`. Keeping this `False` stops Whisper repeating the previous line (the "Thank you… Thank you…" loops) across silences.
- `MEETING_RECORDER_NO_SPEECH_THRESHOLD`: probability above which a segment is treated as silence and dropped. Default: `0.6`.
- `MEETING_RECORDER_HALLUCINATION_SILENCE_THRESHOLD`: seconds — skip silent stretches longer than this when a hallucination is detected (needs word timestamps, which the tool enables automatically). Default: `2`. Set to empty to disable.
- `MEETING_RECORDER_NO_LOGO`: set to `1` to post notifications via osascript (generic icon) instead of the native notifier app. See **Notification Logo**.
- `MEETING_RECORDER_ASYNC_TRANSCRIBE`: set to `0` to transcribe inline in the watcher instead of a detached process — the old behaviour, which makes the recorder deaf until the transcript is done. See **Background Transcription**.
- `MEETING_RECORDER_TRANSCRIBE_CONCURRENCY`: how many transcriptions may run at once. Default: `1` (queue the rest). `0` means no limit.
- `MEETING_RECORDER_TRANSCRIBE_NICE`: niceness added to a detached transcription so it yields to live capture. Default: `10`. `0` disables.
- `MEETING_RECORDER_TRANSCRIBE_QUEUE_TIMEOUT`: seconds a queued transcription waits before giving up (the audio is kept either way). Default: `21600` (6h).
- `MEETING_RECORDER_DISABLE_CLAUDE`: set to `1` to skip the cleanup pass.
- `MEETING_RECORDER_CLAUDE_MODEL`: optional Claude model alias (fallback path).
- `MEETING_RECORDER_CLEANUP_ENGINE`: `openrouter` (default) or `claude`.
- `MEETING_RECORDER_OPENROUTER_CLEANUP_MODEL`: cleanup model (default `google/gemini-2.5-flash`).
- `MEETING_RECORDER_OPENROUTER_CLEANUP_MAX_TOKENS`: output cap (default `65536`).
- `MEETING_RECORDER_OPENROUTER_CLEANUP_TIMEOUT`: seconds per cleanup request (default `900`).
- `MEETING_RECORDER_CLEANUP_MIN_OUTPUT_RATIO`: short-output guard (default `0.4`).
- `MEETING_RECORDER_DIARIZE`: set to `1` to enable acoustic speaker diarization via whisperx (needs whisperx + `HF_TOKEN`). See **Speaker Labels**.
- `MEETING_RECORDER_CALENDAR`: set to `0` to skip the calendar lookup when naming a recording (see **Meeting Names**). Default: `1`.
- `MEETING_RECORDER_CALENDAR_ACCOUNTS`: comma-separated `client=account` pairs passed to `gog` for the calendar lookup (either side may be blank for gog's default). Default: `=,finant=nick@finant.ai` (mantis + finant).
- `MEETING_RECORDER_CALENDAR_TIMEOUT`: seconds each calendar query may take before falling back to the tab title. Default: `6`.
- `MEETING_RECORDER_CALENDAR_START_GRACE_MIN` / `MEETING_RECORDER_CALENDAR_END_GRACE_MIN`: minutes of slack before an event starts / after it ends that still count as "now". Defaults: `10` / `5`.
- `MEETING_RECORDER_GOG_BIN`: path to the `gog` CLI used for the calendar lookup. Default: `gog`.
- `MEETING_RECORDER_POLL_SECONDS`: meeting detection interval. Default: `10`.
- `MEETING_RECORDER_MENUBAR_REFRESH`: set to `0` to stop nudging the SwiftBar menu plugin to re-run on each state change (it then updates only on its once-a-minute poll). Default: on.
- `MEETING_RECORDER_MENUBAR_PLUGIN`: name SwiftBar knows the plugin by, used for the refresh nudge. Default: `meeting-recorder`.
- `MEETING_RECORDER_MIC_DETECT`: set to `0` to disable Slack-huddle (mic-in-use) detection. Default: on.
- `MEETING_RECORDER_MIC_CACHE_SECONDS`: cache window for the mic probe. Default: `3`.
- `MEETING_RECORDER_MIC_BIN`: path to the compiled `mic-probe` helper.
- `MEETING_RECORDER_END_GRACE_SECONDS`: time to wait after meeting disappears before stopping. Default: `45`.
- `MEETING_RECORDER_CHECK_IN_SECONDS`: while recording, ask whether to keep going after this many seconds. Default: `1800` (30 minutes). Set to `0` to disable. Dismissing or ignoring this prompt now **keeps recording** — only clicking "Stop and transcribe" stops it, so an unanswered check-in can no longer cut a meeting short.

## Recording Reliability

The tool records new meetings as `.wav` rather than `.m4a`. Finished captures are archived as lossless FLAC to save space. During capture, WAV files are larger, but they are much safer for long recordings because they remain easier to recover if the process is stopped unexpectedly. Older `.m4a` recordings without a finalized MP4 `moov` atom may not be transcribable.

### Capture the whole meeting, not just your mic

If `MEETING_RECORDER_AUDIO_DEVICE` points at a plain microphone (or falls back to the default), the recording captures **your side clearly and the far side barely** — the other participants only reach the mic as faint speaker bleed. Worse, a browser meeting and `ffmpeg` both holding the same built-in mic can drop a large fraction of the audio. Run `mrec doctor`: it now reports whether the selected device is a loopback (records everyone) or microphone-only (warns), and the watcher posts a notification if it starts a mic-only recording. For full coverage, follow **Audio Setup** above to create a BlackHole aggregate device and point `MEETING_RECORDER_AUDIO_DEVICE` at it by name.

### Lossless audio storage

Finished WAV captures are converted to FLAC before transcription. The recorder compares
SHA-256 hashes of the complete decoded PCM audio, sample rate, channel count and channel
layout before removing the WAV. Existing transcript/rendered links are updated, and a
`<stem>.audio-archive.json` verification receipt is saved beside the recording. Conversion
failure keeps the WAV and does not prevent transcription. Temporary capture parts are never
archived. Set `MEETING_RECORDER_ARCHIVE_FLAC=0` to keep future captures as WAV.

FLAC keeps the same samples and timestamps; it does not downsample or mix channels.
