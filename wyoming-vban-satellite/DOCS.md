# Wyoming VBAN Satellite

Use VBAN audio sources as voice assistant satellites for Home Assistant.

## What is VBAN?

VBAN is a protocol for streaming audio over a local network via UDP.
It is used by software like VoiceMeeter, VBAN Receptor, and various
embedded devices (ESP32, etc.).

## How it works

This addon receives audio from a VBAN stream and bridges it to the
Home Assistant voice pipeline using the Wyoming protocol. This means
any VBAN-capable microphone on your network can act as a voice
satellite.

Optionally, TTS responses can be sent back to a VBAN output stream.

## Configuration interface

Open the app's web interface (**Open web UI** on the app page, or **VBAN
Satellite** in the sidebar if you enabled *Show in sidebar*). It shows each
satellite with only the settings that apply (e.g. the media player settings
only when responses go to a media player, a phrase field only in a phrase
mode). **Save and apply** stores the options (the Configuration tab shows
the same ones, validated by Home Assistant) and applies them **without
restarting the app**, touching only what changed:

- applied at once, the satellite keeps running: announcements (modes, texts, sounds, delay), follow-up on/off (between two exchanges; turning it on reconnects Home Assistant to the satellite once idle), beep, latency and timeout, microphone stream name, VBAN output address/port/stream/volume, media player entity, mic mute tail, debug copies, exchange publishing, TTS engine/voice, debug logging;
- restart of that satellite only (a second or two, Home Assistant reconnects): name, Wyoming port, microphone settings, response output, VBAN output on/off/mode/packets, HTTP port/host (media player output); a satellite added or removed starts or stops alone.

The message after saving says what was done. If the new configuration can't
start (e.g. a port already in use), the previous one is restored and the
error is shown. Pre-3.2 announcement switches are converted to modes when
saving.

The interface also shows the **status** of each satellite (connected to Home
Assistant, microphone level, last audio received), the spoken phrases being
synthesized, the **last exchanges** and the **recent problems** (a satellite
that stopped and was started again, a configuration refused, a discovery
failure); a **Test** button plays each
announcement or the follow-up beep on the satellite's output (with the saved
configuration); **Export** / **Import** save or load the configuration as
YAML (an import is checked and loaded in the editor, then saved like any
change).

The interface is only reachable through Home Assistant (Ingress).

Ports are checked when saving: each Wyoming port and media player HTTP port
must be unique, and none can be 8743 (the configuration interface). A
configuration that fails to start is rolled back, restarting only what it
had changed.

A satellite that stops on its own (a crash, a port taken) is started again
by itself after 5, 10, 30 then 60 s, the others keep running. The
Supervisor's watchdog restarts the app if it stops answering.

## Configuration

Each satellite has a few top-level fields and one block per feature. In the
configuration form, each block is a line that opens on click. Every block
must be present, but can be empty (`{}`): its fields then take their
defaults (`vban_output: {}` = no VBAN output).

```yaml
satellites:
  - name: Bureau
    wyoming_port: 10700
    output: media_player        # vban (default) or media_player
    microphone:
      vban_port: 6980
      stream_name: AtomBureau
    vban_output: {}             # no VBAN output
    media_player:
      entity: media_player.nestmini7039
    followup: {}                # defaults: on, beep, 8 s
    waiting_sounds: {}
    camera_phrase: {}
  - name: Salon
    wyoming_port: 10701
    microphone:
      vban_port: 6980
      stream_name: AtomSalon
    vban_output:
      enabled: true
      address: 192.168.1.51
    media_player: {}
    followup: {}
    waiting_sounds: {}
    camera_phrase: {}
publish_exchanges: true
debug_logging: false
```

- **name**: Name shown in Home Assistant
- **wyoming_port**: TCP port for the Wyoming protocol, unique per satellite (e.g. 10700, 10701…)
- **output**: where responses are played: `vban` (default, `vban_output` block), `media_player` (`media_player` block, with the VBAN output as fallback if enabled) or `none`: responses are not played anywhere (e.g. to test a microphone; the log says `Response not played (output: none)`)

### Microphone (`microphone` block)

- **source**: `vban` (default: the fields below) or `rtsp`: the audio of a camera stream
- **rtsp_url** (source `rtsp`): stream URL, e.g. `rtsp://192.168.0.201:8554/chambre` (a go2rtc stream is best: cameras accept few connections). Credentials in the URL are hidden in the logs.
- **rtsp_transport** (source `rtsp`): `tcp` (default) or `udp`

A camera stream is read with ffmpeg (audio only, converted to 16 kHz mono)
and reconnected when it stops or sends no audio for 5 s (after 1, 2, 5, 10
then 30 s). Logs: `First RTSP audio from …`, `No RTSP audio received for N
seconds`, `RTSP audio resumed`. With an empty `rtsp_url`, that satellite
doesn't start (error in the log); the others do. The VBAN fields are
ignored with source `rtsp`.

Microphone clean-up (any source), applied before the audio is sent to Home
Assistant (and to the wake word):

- **noise_suppression**: `off` (default), `light`, `medium` or `strong` (at most 6, 15 or 25 dB less noise). Learns the background noise during the quiet moments of the last seconds and attenuates it band by band: works on steady noise (computer fan, fridge, hiss), not on TV or other voices. Start with `light` or `medium`: too strong a setting makes the voice sound "metallic" and can hurt recognition.
- **auto_gain**: brings the voice to a steady level (default off), between −12 and +20 dB, only while someone speaks.
- **auto_gain_target_db**: voice level aimed at by the automatic gain, −31 to −3 dBFS (default −18).
- **volume**: fixed microphone gain, 0.1–10 (default 1.0), applied first.
- **follow_ha_entities**: `true` to apply the satellite's *Mic volume*, *Auto gain* and *Noise suppression level* entities of Home Assistant instead of the four settings above (volume, noise suppression, auto gain and its target) (default `false`). Home Assistant creates these entities for Wyoming satellites but doesn't pass them to the pipeline, so on their own they do nothing. Mapping: volume as is; noise `low`/`medium`/`high`/`max` → `light`/`medium`/`strong`/`strong`; auto gain `0` = off, `N` = aim at −N dBFS. Applied live; the last values stay if Home Assistant is unreachable. The entities are found by their registry ids, so renaming them is fine. If Home Assistant ever passes these settings to Wyoming pipelines itself, the processing would be applied twice: turn this off then.

The **Calibrage** tab of the interface measures the background noise and your
voice and proposes, step by step, the volume, the noise suppression level (the
sentence replayed through each level, with a listen button per level), the
automatic gain and its target (a near and a far take), then tests the wake
word: "Dis-moi Jarvis" said 5 times, sent with the current and the proposed
settings to the openWakeWord app (`core-openwakeword:10400`) over its own
connection, never through the pipeline. **Apply** (per step or **Apply all**)
writes to these options, or to the Home Assistant entities when
`follow_ha_entities` is on. Recordings stay in memory and are deleted once
applied, when leaving the tab, or after 15 minutes.
- The DC offset (a constant shift of ESP32 microphones, inaudible) is always removed.

The status tab shows the background noise before and after clean-up; a
`mic_sent` debug copy lets you listen to the result.

End of speech detected by the app (any source). Home Assistant's own
detection ends the speech about 1.7 s after the last word on a Wyoming
satellite (its "end of speech detection" setting of the satellite doesn't
seem to apply to them):

- **end_of_speech**: `true` to let the app end the listening itself (default `false`). During speech recognition (after the wake word, or in a follow-up), it follows the speech on the audio sent to Home Assistant: 30 ms windows more than 10 dB above the background noise. Once there has been at least 0.3 s of speech, then `end_of_speech_silence_ms` of silence, it sends `audio-stop`: Home Assistant transcribes right away. With no speech at all nothing is sent (Home Assistant ends with `stt-no-text-recognized`), and if Home Assistant sees the end first, the app does nothing more. The beep, the responses and the silence sent instead of the microphone (muted while a response plays) aren't counted. Log: `End of speech: 1.5 s of speech, audio-stop after 510 ms of silence`.
- **end_of_speech_silence_ms**: silence after the speech that ends the listening, 300–2000 ms (default 500). Raise it if you pause in your sentences and get cut.
- **end_of_speech_min_listen_ms**: the listening is never ended earlier than this after it opened, 0–5000 ms (default 1000).
- **max_listen_ms**: the listening is ended (`audio-stop`) at most this long after it opened, whatever is heard, 0–30000 ms (default 8000, 0 = no limit). Works with `end_of_speech` off too. When other people keep talking, or the TV goes on, after your request, Home Assistant's detection never hears the end: without this, everything until it gives up is transcribed with your request. Log: `Maximum listening reached (8.0 s, 5.2 s of speech): audio-stop`.
- **`jarvis_parole` event**: while `end_of_speech` or `max_listen_ms` is on (and `publish_exchanges`), the app fires the Home Assistant event `jarvis_parole` (`satellite`, `followup`) once per listening, as soon as 1 s of speech is heard (TV words after a false wake word are shorter). Trigger on it rather than on the satellite going to `listening` to act only when someone really speaks (e.g. mute the TV): a false wake word followed by nothing fires none.

The **Calibrage** tab shows these settings with the background noise the app
compares the speech with, and applies them without a restart.

VBAN source:

- **vban_port**: UDP port to listen on (e.g. 6980)
- **vban_mode**: `unicast` (default) or `multicast`
- **multicast_group**: Multicast group address (e.g. `239.0.0.1`), required when mode is `multicast` (optional, ignored in `unicast` mode)
- **multicast_interface**: address of this host's network interface that joins the group (e.g. `192.168.1.10`); empty (default) lets the system choose, which is the default route's interface. Useful on a host with several interfaces (VLAN, Docker) when no multicast audio arrives. Satellites sharing a VBAN port must use the same one. Multicast sent by the satellite (VBAN output in multicast mode, debug copies to a multicast address) leaves by this interface too; it is kept for that when only the VBAN output is in multicast mode.
- **stream_name**: VBAN stream name routed to this satellite. Leave empty to accept any stream not claimed by another satellite on the same port.

#### Several satellites on the same VBAN port

Several satellites can share one `microphone.vban_port` (e.g. two ESP32
microphones both sending to port 6980). The app opens a single UDP socket
per port and routes each packet by its stream name:

- a packet goes to the satellite whose `stream_name` matches it exactly;
- if no satellite claims that stream name, it goes to the satellite(s) on that port with an empty `stream_name`;
- otherwise it is ignored (logged once per stream).

Give each microphone a distinct VBAN stream name and set it on its
satellite. Satellites sharing a port must use the same
`vban_mode` (and multicast group). If several satellites on a
shared port have no stream name, each of them receives every unclaimed
stream (a warning is logged at startup).

Example: `Bureau` with `stream_name: AtomBureau` and
`Salon` with `stream_name: AtomSalon`, both on port 6980.

### VBAN output (`vban_output` block)

- **enabled**: Send responses back via VBAN (default: `false`)
- **mode**: `unicast` (default) or `multicast`
- **address**: Target IP address (required when enabled)
- **port**: Target UDP port (default: 6980)
- **stream_name**: Name of the outgoing VBAN stream (default: `TTS1`)
- **volume**: Volume multiplier for TTS audio, 0.0–2.0 (default: 1.0). Values above 1.0 clip loud samples.
- **batch_packets**: Number of VBAN packets (256 samples, 16 ms at 16 kHz) sent per wake-up, 1–8 (default: 1). 1 sends one packet every 16 ms, the smoothest stream for receivers with a small UDP queue (e.g. ESP32). Higher values send bursts, which are less sensitive to timer jitter on a busy host but may overflow small receivers.

### Media player output (`media_player` block)

Instead of VBAN, a satellite can play its responses on any Home Assistant
`media_player` (e.g. a Google Nest speaker via Cast). The microphone stays
the VBAN source.

Set `output: media_player`, then in the block:

- **entity**: Target entity, e.g. `media_player.nestmini7039` (required when `output` is `media_player`)
- **http_port**: Port of the small HTTP server that serves the response to the speaker (default: 10800 + satellite position in the list, i.e. 10800 for the first satellite, 10801 for the second…)
- **http_host**: LAN IP of the Home Assistant host, used in the URL given to the speaker. Leave empty to auto-detect.
- **mic_mute_tail_ms**: How long the microphone stays muted after the response has played, 0–5000 ms (default: 250). See below.
- **end_margin_ms** (default 300): a response is over at the first of: the end the media player reports, or the moment it started playing plus the WAV's length plus this margin. A Cast device that reopens its app (it closes after 5 minutes idle) can report the end seconds late (9.4 s of "playing" for 4.1 s of audio); the log says `Media player reported end X.X s after the estimated end` when it does by more than 1 s.

With follow-up on (the satellite drives its runs), the next wake word listening starts as soon as the response is received, while it plays: the microphone is replaced by silence until the end of the sound plus `end_margin_ms` and `mic_mute_tail_ms`, then openWakeWord already has its window full and detects from the first real words (it needed 1 to 1.5 s of audio after the end of the response before). A response that is a question still opens the follow-up after the beep. The log says `Wake word ready X.X s after the end of the response`.
- **keep_awake** (default off): 0.2 s of silence every 4 minutes while the satellite is idle, so the Cast app stays open and the first response doesn't wait for it. Never while the speaker plays or has paused something else; on a speaker shown `off`, only if it comes from the Cast integration (a TV or an amplifier would be turned on).

How it works: the full response is buffered, turned into a WAV file served at
`http://<host>:<port>/tts/<id>.wav`, and played with the
`media_player.play_media` service. Once it has played, the satellite reports
it to Home Assistant. If `play_media` fails (error or 5 s timeout) and VBAN
output is configured (`vban_output` enabled), the response is sent to VBAN instead.

The speaker must be able to reach the HTTP port on the Home Assistant host.
Responses start playing only once fully generated, plus about a second for
Cast to start.

While a response plays on the media player, the satellite sends silence
instead of the microphone audio, so the speaker's voice cannot trigger the
wake word (Home Assistant starts listening again before the response has
played). The microphone is muted as soon as Home Assistant starts sending
the response, and unmuted `mic_mute_tail_ms` after the media player has
finished playing it. Increase the tail if the end of a response still
triggers false wake-ups; lower it if the satellite misses commands spoken
right after a response.

The end of playback is read from the media player state (`playing` →
`idle`…) through the Home Assistant WebSocket API (one connection for the
app, reconnecting automatically). If the WebSocket is not connected, or the
media player is not seen playing within 5 s, the end is estimated from the
response duration + 1.5 s for Cast to start, and a warning is logged (at
most once a minute).

Example: the "Bureau" satellite at the top of this section keeps its VBAN
microphone but answers on a Nest Mini.

### Follow-up without wake word (`followup` block)

When a response is a question (its text ends with `?`, e.g. "Which light
do you want to turn off?"), the satellite listens for the answer right
away, without the wake word. After any other response, the wake word is
needed as usual.

- **enabled**: Enable follow-ups (default: `true`)
- **beep**: Play a short beep (150 ms, 880 Hz) on the satellite's output (VBAN or media player) when it starts listening for the answer (default: `true`)
- **timeout_s**: If no speech is detected within this time, go back to wake word listening, 3–30 s (default: 8). Counted from when the listening really opens (see below).
- Satellite option **stt_timeout_s** (5–120 s, default 15): once the satellite has ended a listening itself (end of speech, no speech), Home Assistant's transcript is awaited this long. Then the satellite resets its connection, like toggling "Muet": Home Assistant cancels its run and reconnects about 3 s later (`Satellite reset after …`). A new run sent while Home Assistant is still working on the previous one would be left deaf by it.
- **beep_output**: `media_player` (default, with the responses) or `vban` (the satellite's VBAN output, which must be enabled: no Cast latency of about 1.5 s on the beep). The response always ends before the beep.
- **beep_latency_ms**: how long the speaker takes to play the beep, 0–3000 ms. Empty (default): 400 ms on VBAN, 1500 ms on a media player whose state can't be followed.

At most 3 follow-ups in a row; then the wake word is required again.

When Home Assistant gives no spoken response (an empty answer), the app sees
the satellite's state go back to idle in Home Assistant and listens for the
wake word again at once (after 60 s if Home Assistant can't be reached).

The follow-up run (Home Assistant's listening, transcription stage) only
starts once the beep has really played, so the satellite shows `listening`
in Home Assistant exactly while you can answer:

- VBAN output: when the beep has been sent, plus `beep_latency_ms`;
- media player: when Home Assistant shows it playing then no longer playing
  the beep (without its state: the beep's length plus `beep_latency_ms`);
- then, if the satellite cut its microphone stream while playing (an Atom
  sends no microphone audio while its speaker plays), when the stream comes
  back; plus `media_player.mic_mute_tail_ms` (250 ms by default);
- at most 4 s after the beep: if the microphone doesn't come back, the
  listening opens anyway (warning in the log).

Until then, no microphone audio is sent: neither the beep nor the end of
the response reaches the transcription. The audio of the first ~300 ms
after the opening (while Home Assistant starts the run) is kept and sent
first. The no-speech timeout starts at that opening, for the app and for
Home Assistant. If Home Assistant ends the follow-up run with an error, the satellite goes
back to the wake word at once. The `idle` state alone never closes an open
follow-up: Home Assistant sets it by itself about 2 s after a response
should have finished playing, whatever run is going on. And whatever happens, a satellite left without any run for 5 s while
connected and not muted listens for the wake word again (warning in the
log). Log: `Follow-up: beep played, mic back after
2.65 s, listening for 3 s`.

How it works: Home Assistant does not tell Wyoming satellites to continue
the conversation, and its automatic restart (`restart_on_end`) always
restarts at the wake word stage. With follow-ups enabled, the satellite
starts each pipeline run itself: once the response has played, it asks for
a run starting at the wake word stage, or at the speech-to-text stage after
a question (the conversation keeps its context, so the answer is
understood). In the Home Assistant debug view, a follow-up run starts at
`stt-start`, without `wake_word-start`. With follow-ups disabled, the
satellite behaves as before (Home Assistant restarts wake word detection
itself).

Wake word detection now resumes only once the response has played. If a
run ends without a spoken response nor an error (empty response), the
satellite goes back to wake word listening after 60 s.

### Announcements (`waiting_sounds` and `camera_phrase` blocks)

Between the end of your request and Jarvis' response, the satellite tells
you what is happening, without disturbing fast commands:

| Situation | Default | Option (mode) |
|---|---|---|
| End of listening (request recorded) | nothing | `waiting_sounds.listen_end_mode`: `none` or `sound` |
| Home Assistant command (response in < 1 s) | nothing | — |
| Local AI thinking (no response after the delay) | phrase "Je réfléchis." | `waiting_sounds.thinking_mode` |
| Internet search (`jarvis_recherche` HA event) | sound, then "Je cherche sur internet." | `waiting_sounds.search_mode` |
| Camera look (`jarvis_vision` HA event) | phrase "Attends, j'observe." | `camera_phrase.mode` |

Modes: `none`, `sound`, `phrase` (spoken text), `sound_then_phrase`.
Each signal is set per satellite; every text and sound can be changed:

- `waiting_sounds`:
  - **listen_end_mode**, **listen_end_file** (WAV replacing the built-in blip: 1200 Hz, 60 ms)
  - **thinking_mode**, **thinking_delay_ms** (300–5000, default 1000), **thinking_text**, **thinking_file**
  - **search_mode**, **search_text**, **search_file**
- `camera_phrase`: **mode**, **text**, **file** (no built-in sound), **tts_engine** / **tts_voice** (this satellite's phrases; empty = app options)
- App options: **announcements_tts_engine** (default `tts.piper`), **announcements_tts_voice** (default `fr_FR-siwis-medium`)

Sound files are WAVs, e.g. `/share/jarvis/observe.wav` (the app has read
access to `/share`). Keep them short: the response waits for them to finish.

How it plays, for each request:

1. Request transcribed: the end-of-listening blip (if enabled), then the thinking delay starts.
2. No response after the delay: the thinking announcement.
3. `jarvis_vision` / `jarvis_recherche` while waiting: if the thinking announcement hasn't started, it is replaced; if it is playing, it finishes first. At most one vision and one search announcement per request. The events don't say which satellite asked: they apply to the satellite(s) waiting for a response.
4. Response arriving during an announcement: the announcement finishes, then the response plays; announcements not started are dropped.
5. The microphone is replaced by silence while an announcement plays.

Phrases are synthesized by Home Assistant's TTS once (at startup, and again
when they change) and cached in `/data/annonces`, so they play immediately.
If synthesis fails, an error is logged and the signal's built-in sound is
played instead (thinking sound for the camera); synthesis is retried.

Before 3.2, `waiting_sounds.thinking` / `search` and `camera_phrase.enabled`
switched the sounds on or off. They are still read when the matching mode is
not set (on = sound, as in 3.1; off = none), with a warning in the log:
remove them to get the new defaults, or set the modes.

### Voice exchanges as Home Assistant events

### Prewarming the conversation agent

Home Assistant builds a different system prompt for each device (the
satellite's area, timers support, before the exposed entities): the
`conversation.process` action, without a device, warms a prompt the
satellites never use. The app warms each satellite's own one, in turn, with
the WebSocket command `conversation/process` (agent of the satellite's
pipeline, its device, "Préchauffage, réponds seulement OK.", a new
conversation): nothing is played, no `jarvis_echange`, no change of state.
A busy satellite is warmed 30 s later; 90 s at most each.

- HA event **`jarvis_prechauffage`** (data `satellites`: optional list of names, all by default), e.g. from an automation at start-up, at 00:01 and every hour.
- HA event **`jarvis_vision_recadrer`** (data: `source`, `destination`: JPEG files under `/media`, different; `camera`: Frigate camera name; `jeton`): crops the photo around the person Frigate sees now on that camera (in progress, or ended less than 15 s ago; the largest if several), with room above the head and on the sides for the hands. Answer: event `jarvis_vision_recadree` (`jeton`, `ok`, `box` = Frigate's person box x, y, width, height in fractions of the frame). `ok: false` when nobody is seen or anything fails: use the whole photo then. Needs the Frigate integration (instance `frigate`) and the HA connection of the app (on with `publish_exchanges`).
- **prewarm_idle_minutes** (global, default 0 = off): warmed again after this many minutes without a question from the satellite.

Log: `Prewarm Bureau: 3.9 s` (under ~6 s the cache was good; 20 s and more the prompt was read again).

### Deaf satellite warning

**deaf_watchdog_minutes** (global, default 0 = off): a warning in the log when a satellite heard speech at least 3 times (its level well above the background, after a quiet second) but no wake word for this many minutes. Nothing is reset automatically: toggle "Muet" in Home Assistant.

### Background speech and error responses

- Satellite option **background_words** (0–200, default 25, 0 = off): a transcript longer than this many words is taken for TV, radio or a conversation heard after a false wake word. Nothing is answered: the satellite resets its connection (as with `stt_timeout_s`), so Home Assistant cancels its run instead of leaving the conversation agent working on it, and reconnects about 3 s later. The exchange is still published as `jarvis_echange` with an empty `response` and `ignored: background_speech`. Log: `Background speech (N words, limit 25): run dropped, no answer`. A real request rarely has more than 20 words; raise the limit if a long dictation gets dropped.
- With `background_words` on, a transcript of at most 3 words that are all fillers (« Oui. », « Si. », « Hum. », « Ouais. », « Allez-y. », « D'accord. »…) is dropped the same way, except in a follow-up where it answers a question. Log: `Background speech ('Oui.' alone): run dropped, no answer`.
- **Error responses are not read aloud**: when the response text is an error message of the conversation agent or of Home Assistant (`API error: …`, `Error talking to API`, `Unexpected error…`), its audio is replaced by a short low two-note sound. The text is still published in `jarvis_echange`. Only when the text comes before the audio (a non-streamed response, as errors are). Log: `Error response not read aloud: …`.

### Wake word clips (`wake_clips` block)

To retrain the wake word model on what really triggers it, the app can keep
the audio of each detection and let you sort it.

- **enabled** (default `false`): record each wake word detection.
- **retention_days** (default 30): unsorted and ignored clips older than this are deleted (sorted ones are kept: they are training data).
- **max_clips** (default 2000): beyond this, unsorted clips go first, then ignored ones, then the oldest sorted ones.
- Satellite option **wake_clips** (default `true`): `false` to leave a satellite out.

What is kept: the audio **sent to Home Assistant** (after volume, noise
suppression and automatic gain, what openWakeWord heard), from 2.5 s before
to 0.5 s after the detection, 16 kHz mono 16-bit. The moment comes from the
`timestamp` Home Assistant sends with the detection when the satellite
started the run (follow-up mode), otherwise from when the detection arrived
minus the measured delay. Follow-up runs (started at the transcription) have
no wake word: no clip. Each clip has a JSON file: satellite, time, wake
word, RMS and peak level, the transcript and response that followed, and a
**suggestion** with its reason: `probablement_faux` (silence after the wake
word, a captured `*bip*`, an overheard conversation: a long sentence or an
answer saying it didn't understand, or reported from Home Assistant),
`probablement_bon` (a normal sentence and an answer), otherwise
`a_verifier`.

**Every clip is listened to and validated by hand, one by one, whatever
the suggestion: nothing is classified automatically, in either direction,
and only validated clips (good or false) go to WakeForge.**

The **Mot-clé** tab opens in **Revue** mode: the unsorted clips, the
"probablement faux" first, then the oldest first. Each one plays when it
shows (or with the replay button), with its room, time, transcript, Jarvis's
response and the suggestion with its reason; the validation buttons only
work once it has been heard:

- **OK, c'était le mot-clé** (key O), **Pas OK, faux déclenchement** (N),
  **Ignorer** (I: unusable, cut, saturated), **Passer** (→: decide later),
  Space to listen again; after a choice the next clip plays;
- **Annuler le dernier choix** puts it back in the queue (and out of the
  inbox);
- above: "12 à revoir · 3 faits aujourd'hui".

The **Liste** mode shows all clips by room and status (keys B, F, I, arrows)
and the count of good and false triggers per room and day.

While a clip plays, its button turns into **Pause** (Space too) and its
progress runs over its waveform; a click on the waveform plays from there.
Meanwhile every satellite sends silence to Home Assistant instead of its
microphone: a clip heard by a satellite doesn't wake the assistant (a command
being listened to is never cut). The real microphone comes back at pause, at
the end, when leaving the tab, or after 30 s at most.

- **notify_review** (default `false`): a Home Assistant notification "X
  extraits du mot-clé à revoir" while more than 20 wait, with a link to the
  app.

Sorted clips are copied for WakeForge to
`/share/wakeforge/inbox/<wake word>/positifs/` (good) or `negatifs/` (false),
`<satellite>_<time>_<id>.wav` with its `.json`; the folder is the model name
without its version (`dis_moi_jarvis-6` → `dis_moi_jarvis`). `manifest.json`
lists them (path, status, sha256, satellite, date, transcript) and is
rewritten at each change. Sorting again moves the file; **Ignorer** removes
it from the inbox. The clips themselves are in `/data/wake_clips`.

"That wasn't for you": the Home Assistant event `jarvis_faux_declenchement`
(data `satellite: Salon`; without it, the last clip of any satellite) flags
that clip "probablement faux" and puts it first in the review; it still has
to be listened to and validated. E.g. from a sentence:

```yaml
automation:
  - alias: Ce n'était pas pour toi
    triggers:
      - trigger: conversation
        command: "ce n'était pas pour toi"
    actions:
      - event: jarvis_faux_declenchement
        event_data:
          satellite: Salon
      - set_conversation_response: "D'accord, je le note."
```

- **publish_exchanges** (app option, default: `true`): after each voice request, fire a `jarvis_echange` event on the Home Assistant event bus, e.g. to show the last commands on a dashboard:

```json
{"satellite": "Bureau", "transcript": "Allume la lumière",
 "response": "Allumé", "followup": false}
```

`followup` is `true` for an answer given without the wake word after a
question. Announcements produce no event. Events are dropped (not queued)
while the Home Assistant WebSocket connection is down. Set to `false` to
publish nothing. To check: Developer tools → Events → listen to
`jarvis_echange`.

### Debug audio copies (`debug_mirror` app option)

To check what a satellite hears or says, send a copy of one of its audio
streams as VBAN to a computer, and listen with VBAN Receptor or VoiceMeeter.
These are copies: the satellite keeps working normally.

```yaml
debug_mirror:
  - satellite: VBAN Satellite Bureau
    stream: mic_sent
    address: 192.168.0.42
    port: 6990
```

- **satellite**: satellite name, exactly as configured
- **stream**:
  - `mic_received`: the microphone as received from the device (sent even when Home Assistant is not connected)
  - `mic_sent`: the audio actually sent to Home Assistant (16 kHz, with the silences of mutes, follow-up beep and waiting sounds) — the most useful to understand why something wasn't heard
  - `tts`: the responses sent by Home Assistant (22.05 kHz, sent in real time)
- **address**, **port** (default 6980): where to send the copy
- **stream_name**: VBAN stream name, default last word of the satellite name + `-rx`, `-tx` or `-tts` (e.g. `Bureau-tx`)

Several entries can target the same address and port: the stream names tell
them apart. A wrong entry (unknown satellite or stream) is ignored with a
warning. Leave the list empty (`debug_mirror: []`) when not debugging.

### Other

- **debug_logging** (app option): Enable verbose logging

### Upgrading from 2.x

Version 3.0 groups the satellite options in blocks. A 2.x configuration is
rejected by Home Assistant until it is rewritten in the new format.

The update itself is installed, but the app can't restart: Home Assistant
reports `Error updating Wyoming VBAN Satellite: App ... has invalid options:
Missing option 'media_player' in satellites`, and a second attempt says
`No update available`. To finish: Configuration tab → ⋮ → Edit in YAML,
replace the content with the new format (see the example above and the
table below), save, then start the app. Option names:

| 2.x | 3.0 |
|---|---|
| `vban_receive_port`, `vban_receive_mode`, `vban_receive_multicast_group`, `vban_receive_stream_name` | `microphone`: `vban_port`, `vban_mode`, `multicast_group`, `stream_name` |
| `tts_output` | `output` |
| `tts_vban_enabled`, `tts_vban_mode`, `tts_vban_address`, `tts_vban_port`, `tts_vban_stream_name`, `tts_vban_volume`, `tts_vban_batch_packets` | `vban_output`: `enabled`, `mode`, `address`, `port`, `stream_name`, `volume`, `batch_packets` |
| `tts_media_player`, `tts_http_port`, `tts_http_host`, `mic_mute_tail_ms` | `media_player`: `entity`, `http_port`, `http_host`, `mic_mute_tail_ms` |
| `followup_enabled`, `followup_beep`, `followup_timeout_s` | `followup`: `enabled`, `beep`, `timeout_s` |
| `thinking_sound_enabled`, `thinking_delay_ms`, `thinking_sound`, `search_sound_enabled`, `search_sound` | `waiting_sounds`: `thinking`, `thinking_delay_ms`, `thinking_file`, `search`, `search_file` |
| `vision_phrase_enabled`, `vision_phrase`, `vision_tts_engine`, `vision_tts_voice` | `camera_phrase`: `enabled`, `text`, `tts_engine`, `tts_voice` |

## Network requirements

- This addon uses **host networking** to properly receive UDP packets (unicast and multicast).
- For multicast, your network switches must support IGMP snooping or have multicast flooding enabled.

## Supported audio formats

The addon accepts VBAN PCM audio at any sample rate and channel count.
It automatically resamples to 16kHz 16-bit mono as required by the
Wyoming voice pipeline.
