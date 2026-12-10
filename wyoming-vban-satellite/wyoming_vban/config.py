"""Satellite configuration: loading from the app options and validation."""

import json
import logging
import socket
from dataclasses import dataclass, field
from typing import Any, Optional

from .const import DEFAULT_VBAN_PORT

_LOGGER = logging.getLogger(__name__)

DEFAULT_TTS_HTTP_PORT = 10800  # + satellite index
DEFAULT_VISION_PHRASE = "Attends, j'observe."
DEFAULT_THINKING_TEXT = "Je réfléchis."
DEFAULT_SEARCH_TEXT = "Je cherche sur internet."
DEFAULT_TTS_ENGINE = "tts.piper"
DEFAULT_TTS_VOICE = "fr_FR-siwis-medium"

MIC_SOURCES = ("vban", "rtsp")
NOISE_SUPPRESSION_LEVELS = ("off", "light", "medium", "strong")
MIC_VOLUME_RANGE = (0.1, 10.0)
UI_PORT = 8743  # the configuration interface (ingress_port, run.sh)
AUTO_GAIN_TARGET_RANGE = (-31.0, -3.0)  # dBFS

# Announcement modes (waiting_sounds.*_mode, camera_phrase.mode)
ANNOUNCEMENT_MODES = ("none", "sound", "phrase", "sound_then_phrase")
LISTEN_END_MODES = ("none", "sound")


# App options (3.0 format): satellite fields grouped in blocks, mapped to
# the flat SatelliteConfig fields. "output" stays at the satellite level.
OPTION_BLOCKS: dict[str, dict[str, str]] = {
    "microphone": {
        "source": "mic_source",
        "rtsp_url": "rtsp_url",
        "rtsp_transport": "rtsp_transport",
        "noise_suppression": "mic_noise_suppression",
        "auto_gain": "mic_auto_gain",
        "volume": "mic_volume",
        "auto_gain_target_db": "mic_auto_gain_target_db",
        "follow_ha_entities": "mic_follow_ha",
        "vban_port": "vban_receive_port",
        "vban_mode": "vban_receive_mode",
        "multicast_group": "vban_receive_multicast_group",
        "multicast_interface": "vban_receive_multicast_interface",
        "stream_name": "vban_receive_stream_name",
        "end_of_speech": "end_of_speech_enabled",
        "end_of_speech_silence_ms": "end_of_speech_silence_ms",
        "end_of_speech_min_listen_ms": "end_of_speech_min_listen_ms",
        "max_listen_ms": "max_listen_ms",
    },
    "vban_output": {
        "enabled": "tts_vban_enabled",
        "mode": "tts_vban_mode",
        "address": "tts_vban_address",
        "port": "tts_vban_port",
        "stream_name": "tts_vban_stream_name",
        "volume": "tts_vban_volume",
        "batch_packets": "tts_vban_batch_packets",
    },
    "media_player": {
        "entity": "tts_media_player",
        "http_port": "tts_http_port",
        "http_host": "tts_http_host",
        "mic_mute_tail_ms": "mic_mute_tail_ms",
        "end_margin_ms": "tts_end_margin_ms",
        "keep_awake": "tts_keep_awake",
    },
    "followup": {
        "enabled": "followup_enabled",
        "beep": "followup_beep",
        "timeout_s": "followup_timeout_s",
        "beep_latency_ms": "followup_beep_latency_ms",
        "beep_output": "followup_beep_output",
    },
    "waiting_sounds": {
        "listen_end_mode": "listen_end_mode",
        "listen_end_file": "listen_end_sound",
        "thinking_mode": "thinking_mode",
        "thinking_text": "thinking_text",
        "search_mode": "search_mode",
        "search_text": "search_text",
        # Before 3.2 (still read: they set the mode when it isn't set)
        "thinking": "thinking_sound_enabled",
        "thinking_delay_ms": "thinking_delay_ms",
        "thinking_file": "thinking_sound",
        "search": "search_sound_enabled",
        "search_file": "search_sound",
    },
    "camera_phrase": {
        "mode": "vision_mode",
        "text": "vision_phrase",
        "file": "vision_sound",
        # Before 3.2 (still read: sets the mode when it isn't set)
        "enabled": "vision_phrase_enabled",
        "tts_engine": "vision_tts_engine",
        "tts_voice": "vision_tts_voice",
    },
}
OPTION_RENAMES = {"output": "tts_output"}


def flatten_satellite_options(options: dict[str, Any]) -> dict[str, Any]:
    """Satellite options in the block format → flat field names.

    Flat (pre-3.0) names are accepted too, e.g. on the command line.
    """
    flat: dict[str, Any] = {}
    for key, value in options.items():
        if key in OPTION_BLOCKS and isinstance(value, dict):
            for sub_key, sub_value in value.items():
                if sub_key in OPTION_BLOCKS[key]:
                    flat[OPTION_BLOCKS[key][sub_key]] = sub_value
                else:
                    _LOGGER.warning("Unknown option %s.%s ignored", key, sub_key)
        else:
            flat[OPTION_RENAMES.get(key, key)] = value
    return flat


class ConfigError(Exception):
    """Invalid satellite configuration."""


@dataclass
class SatelliteConfig:
    """Settings for one satellite (one entry of the `satellites` option)."""

    name: str
    wyoming_port: int = 10700
    vban_receive_port: int = DEFAULT_VBAN_PORT
    vban_receive_mode: str = "unicast"
    vban_receive_multicast_group: str = ""
    # Address of the network interface joining the group ("" = the system's
    # choice, the default route's interface)
    vban_receive_multicast_interface: str = ""
    vban_receive_stream_name: str = ""
    # Microphone source: "vban" (the vban_receive_* fields) or "rtsp" (the
    # audio of a camera stream, e.g. published by go2rtc)
    mic_source: str = "vban"
    rtsp_url: str = ""
    rtsp_transport: str = "tcp"
    # Clean-up before sending to HA: off | light | medium | strong, and
    # automatic gain (DC offset removal is always on)
    mic_noise_suppression: str = "off"
    mic_auto_gain: bool = False
    mic_volume: float = 1.0  # fixed gain, 0.1 to 10 (calibration)
    mic_auto_gain_target_db: float = -18.0  # voice level aimed at by the auto gain
    # HA's Mic volume / Auto gain / Noise suppression entities replace
    # mic_volume, mic_auto_gain and mic_noise_suppression
    mic_follow_ha: bool = False
    tts_vban_enabled: bool = False
    tts_vban_mode: str = "unicast"
    tts_vban_address: str = ""
    tts_vban_port: int = DEFAULT_VBAN_PORT
    tts_vban_stream_name: str = "TTS1"
    tts_vban_volume: float = 1.0
    tts_vban_batch_packets: int = 1
    tts_output: str = "vban"  # vban | media_player | none (responses not played)
    tts_media_player: str = ""
    tts_http_port: int = DEFAULT_TTS_HTTP_PORT
    tts_http_host: str = ""
    mic_mute_tail_ms: int = 250
    # A response on the media player is over at most this long after its
    # length, counted from "playing" (the end Cast reports can come late)
    tts_end_margin_ms: int = 300
    # Keep the Cast app open (it closes after 5 min idle; reopening delays
    # the next response): 0.2 s of silence every 4 min while idle
    tts_keep_awake: bool = False
    # The satellite ended the listening: HA's transcript awaited this long,
    # then the connection is reset (see VbanSatelliteHandler._reset_connection)
    stt_timeout_s: int = 15
    # A transcript longer than this is background speech (TV, radio): the
    # run is dropped before the agent answers (0: off)
    background_words: int = 25
    # End of speech detected by the app during STT (see end_of_speech.py)
    end_of_speech_enabled: bool = False
    end_of_speech_silence_ms: int = 500
    end_of_speech_min_listen_ms: int = 1000
    # Listening capped (audio-stop sent) this long after it opened (0: off)
    max_listen_ms: int = 8000
    followup_enabled: bool = True
    followup_beep: bool = True
    followup_timeout_s: int = 8
    # Speaker latency of the follow-up beep, 0-3000 ms (None: the output's
    # default, 400 ms on VBAN, 1500 ms on a media player without its state)
    followup_beep_latency_ms: Optional[int] = None
    # Where the follow-up beep plays: media_player (with the responses) or vban
    followup_beep_output: str = "media_player"
    # Announcements while the response is prepared. Modes: ANNOUNCEMENT_MODES
    # ("" = not set: default, or from the pre-3.2 booleans below)
    listen_end_mode: str = "none"
    listen_end_sound: str = ""  # WAV replacing the built-in blip
    thinking_mode: str = ""
    thinking_text: str = DEFAULT_THINKING_TEXT
    search_mode: str = ""
    search_text: str = DEFAULT_SEARCH_TEXT
    vision_mode: str = ""
    vision_sound: str = ""  # no built-in sound
    # Pre-3.2 on/off switches (None = not set)
    thinking_sound_enabled: Optional[bool] = None
    search_sound_enabled: Optional[bool] = None
    thinking_delay_ms: int = 1000
    thinking_sound: str = ""  # WAV file replacing the built-in sound
    search_sound: str = ""
    vision_phrase_enabled: Optional[bool] = None
    vision_phrase: str = DEFAULT_VISION_PHRASE
    # Per-satellite TTS engine/voice for the phrases ("" = app options
    # announcements_tts_engine / announcements_tts_voice)
    vision_tts_engine: str = ""
    vision_tts_voice: str = ""
    # Keep its wake word clips (when the app's wake_clips.enabled is on)
    wake_clips: bool = True

    @classmethod
    def from_options(cls, options: dict[str, Any], index: int) -> "SatelliteConfig":
        """Build from one `satellites` entry; missing/null values use defaults."""
        values = {
            key: value
            for key, value in flatten_satellite_options(options).items()
            if key in cls.__dataclass_fields__ and value is not None
        }
        values.setdefault("name", f"VBAN Satellite {index + 1}")
        values.setdefault("tts_http_port", DEFAULT_TTS_HTTP_PORT + index)
        return cls(**values)

    def normalize(self) -> None:
        """Clean up options and clamp numeric ones to their valid range."""
        self.name = self.name.strip()
        for attr in ("tts_vban_address", "tts_media_player", "tts_http_host"):
            setattr(self, attr, getattr(self, attr).strip())
        self.vban_receive_stream_name = vban_name(
            self.vban_receive_stream_name, "microphone.stream_name", self.name)
        self.tts_vban_stream_name = vban_name(
            self.tts_vban_stream_name, "vban_output.stream_name", self.name) or "TTS1"
        self.mic_source = self.mic_source.strip() or "vban"
        if self.mic_source not in MIC_SOURCES:
            _LOGGER.warning(
                "[%s] microphone.source '%s' unknown (vban, rtsp): using vban",
                self.name, self.mic_source,
            )
            self.mic_source = "vban"
        self.rtsp_url = self.rtsp_url.strip()
        if self.rtsp_transport not in ("tcp", "udp"):
            self.rtsp_transport = "tcp"
        volume = max(MIC_VOLUME_RANGE[0], min(MIC_VOLUME_RANGE[1], float(self.mic_volume)))
        if volume != self.mic_volume:
            _LOGGER.warning(
                "[%s] microphone.volume %s clamped to %s (valid range %s-%s)",
                self.name, self.mic_volume, volume, *MIC_VOLUME_RANGE,
            )
            self.mic_volume = volume
        target = max(AUTO_GAIN_TARGET_RANGE[0],
                     min(AUTO_GAIN_TARGET_RANGE[1], float(self.mic_auto_gain_target_db)))
        if target != self.mic_auto_gain_target_db:
            _LOGGER.warning(
                "[%s] microphone.auto_gain_target_db %s clamped to %s (valid range %s-%s)",
                self.name, self.mic_auto_gain_target_db, target, *AUTO_GAIN_TARGET_RANGE,
            )
        self.mic_auto_gain_target_db = target
        if self.mic_noise_suppression not in NOISE_SUPPRESSION_LEVELS:
            _LOGGER.warning(
                "[%s] microphone.noise_suppression '%s' unknown (%s): using off",
                self.name, self.mic_noise_suppression, ", ".join(NOISE_SUPPRESSION_LEVELS),
            )
            self.mic_noise_suppression = "off"
        # The multicast group is only used in multicast mode (and optional
        # in the schema): ignore a leftover value in unicast mode.
        self.vban_receive_multicast_group = (
            self.vban_receive_multicast_group.strip()
            if self.vban_receive_mode == "multicast" else ""
        )
        # The interface also sends multicast (VBAN output, debug copies)
        self.vban_receive_multicast_interface = (
            self.vban_receive_multicast_interface.strip()
            if "multicast" in (self.vban_receive_mode, self.tts_vban_mode) else ""
        )

        volume = max(0.0, min(2.0, self.tts_vban_volume))
        if volume != self.tts_vban_volume:
            _LOGGER.warning(
                "[%s] vban_output.volume %.2f clamped to %.2f (valid range 0.0-2.0)",
                self.name, self.tts_vban_volume, volume,
            )
            self.tts_vban_volume = volume

        batch = max(1, min(8, self.tts_vban_batch_packets))
        if batch != self.tts_vban_batch_packets:
            _LOGGER.warning(
                "[%s] vban_output.batch_packets %d clamped to %d (valid range 1-8)",
                self.name, self.tts_vban_batch_packets, batch,
            )
            self.tts_vban_batch_packets = batch

        tail = max(0, min(5000, self.mic_mute_tail_ms))
        if tail != self.mic_mute_tail_ms:
            _LOGGER.warning(
                "[%s] media_player.mic_mute_tail_ms %d clamped to %d (valid range 0-5000)",
                self.name, self.mic_mute_tail_ms, tail,
            )
            self.mic_mute_tail_ms = tail

        for name, low, high in (("stt_timeout_s", 5, 120),
                                ("background_words", 0, 200),
                                ("end_of_speech_silence_ms", 300, 2000),
                                ("end_of_speech_min_listen_ms", 0, 5000),
                                ("max_listen_ms", 0, 30000)):
            value = max(low, min(high, int(getattr(self, name))))
            if value != getattr(self, name):
                _LOGGER.warning(
                    "[%s] microphone.%s %s clamped to %d (valid range %d-%d)",
                    self.name, name, getattr(self, name), value, low, high,
                )
                setattr(self, name, value)
        timeout = max(3, min(30, self.followup_timeout_s))
        if timeout != self.followup_timeout_s:
            _LOGGER.warning(
                "[%s] followup.timeout_s %d clamped to %d (valid range 3-30)",
                self.name, self.followup_timeout_s, timeout,
            )
            self.followup_timeout_s = timeout

        margin = max(0, min(5000, int(self.tts_end_margin_ms)))
        if margin != self.tts_end_margin_ms:
            _LOGGER.warning(
                "[%s] media_player.end_margin_ms %s clamped to %d (valid range 0-5000)",
                self.name, self.tts_end_margin_ms, margin,
            )
        self.tts_end_margin_ms = margin
        if self.followup_beep_output not in ("media_player", "vban"):
            _LOGGER.warning(
                "[%s] followup.beep_output '%s' unknown (media_player, vban): using media_player",
                self.name, self.followup_beep_output,
            )
            self.followup_beep_output = "media_player"

        if self.followup_beep_latency_ms is not None:
            latency = max(0, min(3000, int(self.followup_beep_latency_ms)))
            if latency != self.followup_beep_latency_ms:
                _LOGGER.warning(
                    "[%s] followup.beep_latency_ms %s clamped to %d (valid range 0-3000)",
                    self.name, self.followup_beep_latency_ms, latency,
                )
            self.followup_beep_latency_ms = latency

        delay = max(300, min(5000, self.thinking_delay_ms))
        if delay != self.thinking_delay_ms:
            _LOGGER.warning(
                "[%s] waiting_sounds.thinking_delay_ms %d clamped to %d (valid range 300-5000)",
                self.name, self.thinking_delay_ms, delay,
            )
            self.thinking_delay_ms = delay
        self.thinking_sound = self.thinking_sound.strip()
        self.search_sound = self.search_sound.strip()
        self.vision_phrase = self.vision_phrase.strip() or DEFAULT_VISION_PHRASE
        self.thinking_text = self.thinking_text.strip() or DEFAULT_THINKING_TEXT
        self.search_text = self.search_text.strip() or DEFAULT_SEARCH_TEXT
        self.vision_tts_engine = self.vision_tts_engine.strip()
        self.vision_tts_voice = self.vision_tts_voice.strip()
        self.listen_end_sound = self.listen_end_sound.strip()
        self.vision_sound = self.vision_sound.strip()
        self._resolve_announcement_modes()

    def _resolve_announcement_modes(self) -> None:
        """Set each announcement mode: explicit, from the pre-3.2 switches
        (on = built-in sound, kept as in 3.1), or the default."""
        legacy = []

        def resolve(mode: str, switch: Optional[bool], on: str, default: str,
                    old_name: str, new_name: str) -> str:
            mode = mode.strip()
            if not mode and switch is not None:
                legacy.append(f"{old_name} → {new_name}: {on if switch else 'none'}")
                return on if switch else "none"
            if mode and mode not in ANNOUNCEMENT_MODES:
                _LOGGER.warning(
                    "[%s] %s '%s' unknown (%s): using %s",
                    self.name, new_name, mode, ", ".join(ANNOUNCEMENT_MODES), default,
                )
                return default
            return mode or default

        self.thinking_mode = resolve(
            self.thinking_mode, self.thinking_sound_enabled, "sound", "phrase",
            "waiting_sounds.thinking", "waiting_sounds.thinking_mode",
        )
        self.search_mode = resolve(
            self.search_mode, self.search_sound_enabled, "sound", "sound_then_phrase",
            "waiting_sounds.search", "waiting_sounds.search_mode",
        )
        self.vision_mode = resolve(
            self.vision_mode, self.vision_phrase_enabled, "phrase", "phrase",
            "camera_phrase.enabled", "camera_phrase.mode",
        )
        mode = self.listen_end_mode.strip() or "none"
        if mode not in LISTEN_END_MODES:
            _LOGGER.warning(
                "[%s] waiting_sounds.listen_end_mode '%s' unknown (none, sound): "
                "using none", self.name, mode,
            )
            mode = "none"
        self.listen_end_mode = mode
        if legacy:
            _LOGGER.warning(
                "[%s] Deprecated announcement options, converted: %s. Since 3.2 "
                "each signal has a mode (none, sound, phrase, sound_then_phrase): "
                "remove these options to get the new defaults (spoken phrases), "
                "or set the modes. See DOCS, Announcements.",
                self.name, "; ".join(legacy),
            )


MIRROR_STREAMS = ("mic_received", "mic_sent", "tts")


def vban_name(name: str, what: str, owner: str) -> str:
    """A VBAN stream name: 16 ASCII characters at most (the protocol's);
    others never match (receive) or can't be sent."""
    name = name.strip()
    clean = name.encode("ascii", "ignore").decode()[:16]
    if clean != name:
        _LOGGER.warning(
            "[%s] %s '%s' changed to '%s': VBAN stream names are 16 ASCII "
            "characters at most", owner, what, name, clean,
        )
    return clean


@dataclass
class DebugMirror:
    """Copy of one satellite audio stream sent as VBAN for debugging."""

    satellite: str
    stream: str  # one of MIRROR_STREAMS
    address: str
    port: int = DEFAULT_VBAN_PORT
    stream_name: str = ""  # VBAN stream name (default: <satellite>-<stream>)

    def vban_stream_name(self) -> str:
        """VBAN stream names are 16 ASCII chars max: last word of the
        satellite name + short stream suffix, e.g. "Bureau-tx"."""
        if self.stream_name:
            return vban_name(self.stream_name, "debug_mirror stream_name", self.satellite)
        suffix = {"mic_received": "rx", "mic_sent": "tx", "tts": "tts"}[self.stream]
        word = (self.satellite.split() or ["sat"])[-1]
        word = "".join(c for c in word if c.isascii() and c.isalnum()) or "sat"
        return f"{word[:16 - len(suffix) - 1]}-{suffix}"


@dataclass
class AppOptions:
    satellites: list[SatelliteConfig]
    debug_logging: bool = False
    publish_exchanges: bool = True
    debug_mirrors: list[DebugMirror] = field(default_factory=list)
    announcements_tts_engine: str = DEFAULT_TTS_ENGINE
    announcements_tts_voice: str = DEFAULT_TTS_VOICE
    # Wake word clips (wake_clips block)
    wake_clips_enabled: bool = False
    wake_clips_retention_days: int = 30
    wake_clips_max: int = 2000
    wake_clips_notify: bool = False  # HA notification when the review queue grows
    # Conversation agent prewarmed again after this long without a question
    # (0: only on the jarvis_prechauffage event); see prewarm.py
    prewarm_idle_minutes: int = 0
    # Warn when a satellite heard speech but no wake word for this long (0: off)
    deaf_watchdog_minutes: int = 0

def load_options(path: str) -> AppOptions:
    """Read the app options file."""
    with open(path, encoding="utf-8") as options_file:
        return parse_options(json.load(options_file))


def parse_options(options: dict[str, Any]) -> AppOptions:
    """App options (as stored by the Supervisor) → AppOptions."""
    satellites = [
        SatelliteConfig.from_options(entry, index)
        for index, entry in enumerate(options.get("satellites") or [])
    ]
    publish = options.get("publish_exchanges")
    mirrors = [
        DebugMirror(**{
            key: value for key, value in entry.items()
            if key in DebugMirror.__dataclass_fields__ and value is not None
        })
        for entry in options.get("debug_mirror") or []
    ]
    clips = options.get("wake_clips") or {}
    if not isinstance(clips, dict):
        clips = {}
    return AppOptions(
        wake_clips_enabled=bool(clips.get("enabled")),
        wake_clips_retention_days=max(1, min(365, int(clips.get("retention_days") or 30))),
        wake_clips_max=max(10, min(20000, int(clips.get("max_clips") or 2000))),
        wake_clips_notify=bool(clips.get("notify_review")),
        satellites=satellites,
        debug_logging=bool(options.get("debug_logging")),
        prewarm_idle_minutes=max(0, min(1440, int(options.get("prewarm_idle_minutes") or 0))),
        deaf_watchdog_minutes=max(0, min(1440, int(options.get("deaf_watchdog_minutes") or 0))),
        publish_exchanges=True if publish is None else bool(publish),
        debug_mirrors=mirrors,
        announcements_tts_engine=(
            (options.get("announcements_tts_engine") or "").strip() or DEFAULT_TTS_ENGINE
        ),
        announcements_tts_voice=(
            (options.get("announcements_tts_voice") or "").strip() or DEFAULT_TTS_VOICE
        ),
    )


def validate_mirrors(
    mirrors: list[DebugMirror], satellites: list[SatelliteConfig], quiet: bool = False,
) -> list[DebugMirror]:
    """Keep the valid debug mirrors (a wrong one only logs a warning,
    unless quiet)."""
    names = {sat.name for sat in satellites}
    valid = []
    log = _LOGGER.debug if quiet else _LOGGER.warning
    for mirror in mirrors:
        if mirror.satellite not in names:
            log(
                "debug_mirror: unknown satellite '%s' (satellites: %s), ignored",
                mirror.satellite, ", ".join(sorted(names)),
            )
        elif mirror.stream not in MIRROR_STREAMS:
            log(
                "debug_mirror: unknown stream '%s' (%s), ignored",
                mirror.stream, ", ".join(MIRROR_STREAMS),
            )
        elif not mirror.address.strip():
            log("debug_mirror: no address for %s, ignored", mirror.satellite)
        else:
            mirror.address = mirror.address.strip()
            valid.append(mirror)
    return valid


def _is_ipv4_multicast(address: str) -> bool:
    parts = address.split(".")
    if len(parts) != 4 or not all(p.isdigit() and int(p) <= 255 for p in parts):
        return False
    return 224 <= int(parts[0]) <= 239


def _warn_unused_output_options(sat: SatelliteConfig) -> None:
    """Options that need an output the satellite doesn't have: said at
    the save, not discovered later (or never)."""
    vban_output = sat.tts_output != "none" and sat.tts_vban_enabled
    if (sat.followup_enabled and sat.followup_beep and sat.followup_beep_output == "vban"
            and not vban_output):
        _LOGGER.warning(
            "[%s] followup.beep_output is vban but the VBAN output is off: "
            "the beep plays on the media_player", sat.name,
        )
    if sat.tts_output != "media_player":
        if sat.tts_keep_awake:
            _LOGGER.warning(
                "[%s] media_player.keep_awake is on but the output isn't "
                "media_player: ignored", sat.name,
            )
        if sat.tts_end_margin_ms != SatelliteConfig.tts_end_margin_ms:
            _LOGGER.warning(
                "[%s] media_player.end_margin_ms is set but the output isn't "
                "media_player: ignored", sat.name,
            )


def validate(satellites: list[SatelliteConfig], strict: bool = False) -> None:
    """Check per-satellite settings and conflicts between satellites.

    Raises ConfigError on a fatal problem; logs warnings for ambiguous
    stream routing on a shared VBAN port. A camera satellite without its
    RTSP URL is removed from the list with an error (the others still
    start), or raises ConfigError if strict (configuration interface).
    """
    for sat in list(satellites):
        sat.normalize()
        if sat.mic_source == "rtsp" and not sat.rtsp_url:
            message = (
                f"Satellite '{sat.name}': microphone.source is rtsp but "
                "microphone.rtsp_url is empty (e.g. rtsp://192.168.0.201:8554/chambre)"
            )
            if strict:
                raise ConfigError(message)
            _LOGGER.error("%s: this satellite is not started", message)
            satellites.remove(sat)

    if not satellites:
        raise ConfigError("No satellite configured")

    # Satellites are told apart by name (runners, announcements, HA
    # entities, calibration): a duplicate would leave an orphan running
    names: dict[str, str] = {}
    for sat in satellites:
        if not sat.name:
            raise ConfigError("A satellite has an empty name")
        key = sat.name.casefold()
        if key in names:
            raise ConfigError(
                f"Two satellites are named '{sat.name}': each satellite needs "
                "its own name."
            )
        names[key] = sat.name

    wyoming_ports: dict[int, str] = {}
    http_ports: dict[int, str] = {}
    # VBAN receive port -> satellites listening on it
    by_vban_port: dict[int, list[SatelliteConfig]] = {}

    for sat in satellites:
        if sat.wyoming_port in wyoming_ports:
            raise ConfigError(
                f"Satellite '{sat.name}' uses Wyoming port {sat.wyoming_port} which "
                f"is already taken by '{wyoming_ports[sat.wyoming_port]}'. Each "
                "satellite must have a unique wyoming_port."
            )
        wyoming_ports[sat.wyoming_port] = sat.name

        if (
            sat.mic_source == "vban"
            and sat.vban_receive_mode == "multicast"
            and not sat.vban_receive_multicast_group
        ):
            raise ConfigError(
                f"Satellite '{sat.name}': microphone.vban_mode is multicast but "
                "microphone.multicast_group is empty. Set the multicast group "
                "address (e.g. 239.0.0.1), or use unicast mode."
            )
        if (
            sat.mic_source == "vban"
            and sat.vban_receive_mode == "multicast"
            and not _is_ipv4_multicast(sat.vban_receive_multicast_group)
        ):
            raise ConfigError(
                f"Satellite '{sat.name}': microphone.multicast_group "
                f"'{sat.vban_receive_multicast_group}' isn't an IPv4 multicast address "
                "(224.0.0.0 to 239.255.255.255, e.g. 239.0.0.1)"
            )
        _warn_unused_output_options(sat)
        if sat.vban_receive_multicast_interface:
            try:
                socket.inet_aton(sat.vban_receive_multicast_interface)
            except OSError:
                raise ConfigError(
                    f"Satellite '{sat.name}': microphone.multicast_interface "
                    f"'{sat.vban_receive_multicast_interface}' isn't an IPv4 address "
                    "(the address of the network interface, e.g. 192.168.1.10)"
                ) from None

        if sat.tts_output != "none" and sat.tts_vban_enabled and not sat.tts_vban_address:
            raise ConfigError(
                f"Satellite '{sat.name}': vban_output is enabled but vban_output.address "
                "is empty"
            )

        if sat.tts_output == "media_player":
            if not sat.tts_media_player.startswith("media_player."):
                raise ConfigError(
                    f"Satellite '{sat.name}': output is media_player but "
                    f"media_player.entity is not a media_player entity_id: "
                    f"'{sat.tts_media_player}'"
                )
            if sat.tts_http_port in http_ports:
                raise ConfigError(
                    f"Satellite '{sat.name}' uses media_player.http_port {sat.tts_http_port} "
                    f"which is already taken by '{http_ports[sat.tts_http_port]}'"
                )
            http_ports[sat.tts_http_port] = sat.name

        if sat.mic_source == "vban":
            by_vban_port.setdefault(sat.vban_receive_port, []).append(sat)

    # TCP ports opened by the app: Wyoming servers, TTS HTTP servers and the
    # interface must all differ (otherwise only seen when one fails to start)
    tcp_ports: dict[int, str] = {UI_PORT: "the configuration interface"}
    for port, owner in [(p, f"satellite '{n}' (Wyoming port)") for p, n in wyoming_ports.items()] + [
        (p, f"satellite '{n}' (media_player.http_port)") for p, n in http_ports.items()
    ]:
        if port in tcp_ports:
            raise ConfigError(
                f"Port {port} is used by {owner} and by {tcp_ports[port]}: choose "
                "another port."
            )
        tcp_ports[port] = owner

    for port, sats in by_vban_port.items():
        if len(sats) < 2:
            continue

        # One socket per port: all its satellites must agree on how to open it
        modes = {(s.vban_receive_mode, s.vban_receive_multicast_group,
                  s.vban_receive_multicast_interface if s.vban_receive_mode == "multicast"
                  else "") for s in sats}
        if len(modes) > 1:
            raise ConfigError(
                f"Satellites {', '.join(s.name for s in sats)} share VBAN port "
                f"{port} but use different microphone.vban_mode / multicast_group / "
                "multicast_interface. Satellites on the same port must use the same "
                "mode, group and interface."
            )

        names: dict[str, list[str]] = {}
        for sat in sats:
            names.setdefault(sat.vban_receive_stream_name, []).append(sat.name)
        for stream, owners in names.items():
            if len(owners) < 2:
                continue
            if stream:
                _LOGGER.warning(
                    "Satellites %s share VBAN port %d with the same stream name "
                    "'%s': they will all receive the same audio",
                    ", ".join(owners), port, stream,
                )
            else:
                _LOGGER.warning(
                    "Satellites %s share VBAN port %d without "
                    "microphone.stream_name: they will all receive every "
                    "unclaimed stream on this port. Set microphone.stream_name "
                    "to route each stream to one satellite.",
                    ", ".join(owners), port,
                )
        if len(names.get("", [])) == 1:
            _LOGGER.info(
                "VBAN port %d: %s has no microphone.stream_name and receives "
                "every stream not claimed by another satellite on this port",
                port, names[""][0],
            )
