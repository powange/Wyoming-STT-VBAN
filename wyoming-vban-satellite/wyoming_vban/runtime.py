"""Runs the satellites of the app; can be reloaded with new options."""

import asyncio
import audioop
import collections
import contextlib
import dataclasses
import logging
import math
import os
import time
import wave
import weakref
from typing import Any, Callable, Iterator, Optional

import aiohttp
from wyoming.server import AsyncServer

from .config import (
    AppOptions,
    ConfigError,
    DebugMirror,
    SatelliteConfig,
    validate_mirrors,
)
from .const import WYOMING_CHANNELS, WYOMING_RATE, WYOMING_WIDTH
from .discovery import Discovery
from .wake_clips import ClipRecorder, ClipStore
from .ha_audio import HaAudioSync, HaMicSettings, auto_gain_settings
from .ha_ws import SUPERVISOR_WS_URL, HaCommandError, HaStateWatcher, HaUnavailable
from .calibration import CLIP_THRESHOLD, LevelMeter
from .end_of_speech import EndOfSpeechSettings
from .prewarm import EVENT_TYPE as PREWARM_EVENT
from .prewarm import Prewarmer
from .vision_crop import EVENT_TYPE as VISION_CROP_EVENT
from .vision_crop import VisionCropper
from .calibration import _clipped as calibration_clipped
from .mic_filter import MicFilter
from .mirror import SatelliteMirrors
from .media_player import MediaPlayerOutput, build_wav, detect_local_ip
from .satellite import (
    SATELLITE_NAME,
    LISTEN_END_NOTES,
    SEARCH_NOTES,
    THINKING_NOTES,
    Announcement,
    Cue,
    FollowupSettings,
    MicMute,
    VbanSatelliteHandler,
    WaitingCues,
    make_beep,
    make_satellite_info,
    notify_search,
    notify_vision,
)
from .rtsp_source import RtspSource, mask_url
from .tts_phrase import TtsPhrase, remove_legacy_cache, remove_stale_phrases
from .vban import VbanPacket, VbanReceiver, VbanSender, WyomingConverter

_LOGGER = logging.getLogger(__name__)




class SatelliteLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        name = SATELLITE_NAME.get()
        record.satellite = f"[{name}] " if name else ""
        return True


def _build_zeroconf_name(satellite_name: str, port: int) -> str:
    """Build a Zeroconf name unique per satellite.

    The default Wyoming Zeroconf name is just the host MAC address, which
    collides when multiple satellites run on the same machine. We append
    the port to disambiguate and sanitize the satellite name for mDNS.
    """
    # Keep only alphanumerics and hyphens (mDNS label restrictions)
    safe_name = "".join(c if c.isalnum() or c == "-" else "-" for c in satellite_name)
    safe_name = safe_name.strip("-").lower() or "satellite"
    return f"{safe_name}-{port}"


# Sounds read: path -> ((modification time, size), sound). Each change of
# configuration builds every satellite's announcements again: an unchanged
# file isn't read (nor logged) again
_CUE_CACHE: dict[str, tuple[tuple[int, int], Cue]] = {}


def _load_cue(path: str, default: Optional[Cue]) -> Optional[Cue]:
    """WAV file if configured and readable, otherwise the default sound."""
    if path:
        try:
            stat = os.stat(path)
            key = (stat.st_mtime_ns, stat.st_size)
            cached = _CUE_CACHE.get(path)
            if cached is not None and cached[0] == key:
                return cached[1]
            cue = Cue.from_wav(path)
            _CUE_CACHE[path] = (key, cue)
            _LOGGER.info("  Sound %s: %.2fs", path, cue.duration)
            if cue.duration > 1.0:
                _LOGGER.warning(
                    "  %s lasts %.1fs: the response waits for it to finish",
                    path, cue.duration,
                )
            return cue
        except (OSError, EOFError, wave.Error) as err:
            _LOGGER.warning("  Cannot read %s (%s), using the built-in sound", path, err)
    return default


class PhraseRegistry:
    """One TtsPhrase per distinct (text, engine, voice), shared by all
    satellites and signals."""

    def __init__(self, cache_dir: str, engine: str, voice: str):
        self.cache_dir = cache_dir
        self.engine = engine  # app-wide defaults
        self.voice = voice
        self._phrases: dict[tuple[str, str, str], TtsPhrase] = {}

    def get(self, text: str, engine: str = "", voice: str = "") -> TtsPhrase:
        key = (text, engine or self.engine, voice or self.voice)
        if key not in self._phrases:
            self._phrases[key] = TtsPhrase(*key, cache_dir=self.cache_dir)
        return self._phrases[key]

    @property
    def phrases(self) -> list[TtsPhrase]:
        return list(self._phrases.values())


def _announcement(
    mode: str, sound_file: str, builtin: Optional[Cue], text: str,
    cfg: SatelliteConfig, phrases: PhraseRegistry,
) -> Optional[Announcement]:
    """The announcement for one signal (None if its mode is "none")."""
    if mode == "none":
        return None
    sound = _load_cue(sound_file, builtin)
    phrase = None
    if mode in ("phrase", "sound_then_phrase"):
        phrase = phrases.get(text, cfg.vision_tts_engine, cfg.vision_tts_voice)
    return Announcement(
        sound=sound if mode in ("sound", "sound_then_phrase") else None,
        phrase=phrase,
        # Phrase not synthesized: this signal's sound (vision has no
        # built-in one: the thinking sound)
        fallback=sound or Cue.tones(THINKING_NOTES, 0.15),
    )


def _waiting_cues(cfg: SatelliteConfig, phrases: PhraseRegistry) -> WaitingCues:
    return WaitingCues(
        listen_end=_announcement(
            cfg.listen_end_mode, cfg.listen_end_sound,
            Cue.tones(LISTEN_END_NOTES, 0.12), "", cfg, phrases,
        ),
        thinking=_announcement(
            cfg.thinking_mode, cfg.thinking_sound, Cue.tones(THINKING_NOTES, 0.15),
            cfg.thinking_text, cfg, phrases,
        ),
        thinking_delay_s=cfg.thinking_delay_ms / 1000,
        search=_announcement(
            cfg.search_mode, cfg.search_sound, Cue.tones(SEARCH_NOTES, 0.2),
            cfg.search_text, cfg, phrases,
        ),
        vision=_announcement(
            cfg.vision_mode, cfg.vision_sound, None, cfg.vision_phrase, cfg, phrases,
        ),
    )


class ExchangePublisher:
    """Publishes voice exchanges as HA events; keeps the last ones for the
    configuration interface. Settings can change while running."""

    HISTORY = 20

    def __init__(self, enabled: bool, watcher: Optional[HaStateWatcher]):
        self.enabled = enabled
        self.watcher = watcher
        self.history: collections.deque[dict] = collections.deque(maxlen=self.HISTORY)

    async def fire_event(self, event_type: str, data: dict) -> bool:
        self.history.append({"time": time.time(), **data})
        if not self.enabled or self.watcher is None:
            return False
        return await self.watcher.fire_event(event_type, data)


# Satellite settings that need the satellite to be restarted when they
# change (sockets, servers, outputs created at start); the others are
# applied while it runs
RESTART_FIELDS = (
    "name", "wyoming_port", "vban_receive_port", "vban_receive_mode",
    "vban_receive_multicast_group", "vban_receive_multicast_interface", "tts_output",
    "tts_vban_enabled", "tts_vban_mode", "tts_vban_batch_packets",
    "tts_http_port", "tts_http_host",
    "mic_source", "rtsp_url", "rtsp_transport",
)


# Only used by the media_player output (the default HTTP port follows the
# satellite's position in the list: removing one shifts the next ones)
MEDIA_PLAYER_FIELDS = ("tts_http_port", "tts_http_host")


def needs_restart(old: SatelliteConfig, new: SatelliteConfig) -> bool:
    media_player = "media_player" in (old.tts_output, new.tts_output)
    return any(
        getattr(old, f) != getattr(new, f) for f in RESTART_FIELDS
        if media_player or f not in MEDIA_PLAYER_FIELDS
    )


class MicFeed:
    """A satellite's microphone for its Wyoming connections: each packet
    converted once (WyomingConverter keeps the resampling continuous).

    Only the newest connection gets the audio: when HA reconnects while an
    old TCP connection is still half open, both would otherwise run the
    same clean-up filter on every packet.
    """

    def __init__(self) -> None:
        self._callbacks: list[Callable[[VbanPacket, bytes], None]] = []

    def subscribe(self, callback: Callable[[VbanPacket, bytes], None]) -> None:
        if callback in self._callbacks:
            return
        if self._callbacks:
            _LOGGER.info("New Home Assistant connection: the previous one gets no more audio")
        self._callbacks.append(callback)

    def unsubscribe(self, callback: Callable[[VbanPacket, bytes], None]) -> None:
        if callback in self._callbacks:
            self._callbacks.remove(callback)

    def dispatch(self, packet: VbanPacket, pcm: bytes) -> None:
        if self._callbacks:
            self._callbacks[-1](packet, pcm)


# Recent problems, shown in the status tab (the app has one runtime)
PROBLEMS: collections.deque[dict[str, Any]] = collections.deque(maxlen=10)


def report_problem(text: str) -> None:
    PROBLEMS.append({"time": time.time(), "text": text})


def _ms_to_s(value: Optional[int]) -> Optional[float]:
    return None if value is None else value / 1000


def _log_task_failure(what: str) -> Callable[[asyncio.Task], None]:
    """Done-callback logging an unexpected end of a background task."""

    def done(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.error("%s stopped: %s", what, task.exception(), exc_info=task.exception())
            report_problem(f"{what} arrêté : {task.exception()}")

    return done


class SatelliteRunner:
    """One satellite: Wyoming server, TTS outputs, Zeroconf, debug copies.

    Its output objects are kept so that most settings apply while it runs.
    """

    LEVEL_WINDOW_S = 1.0  # microphone level = peak over this window
    STATS_WINDOW_S = 10.0  # noise floor and peak over this window

    def __init__(
        self,
        cfg: SatelliteConfig,
        receiver: Optional[VbanReceiver],
        watcher: Optional[HaStateWatcher],
        publisher: ExchangePublisher,
        cues: WaitingCues,
        mirrors: list[DebugMirror],
        discovery: Optional[Discovery] = None,
    ):
        self.cfg = cfg
        self.discovery = discovery or Discovery()
        # Microphone: the shared VBAN receiver of the port, or this
        # satellite's own camera stream reader
        self.rtsp: Optional[RtspSource] = None
        self._rtsp_task: Optional[asyncio.Task] = None
        if cfg.mic_source == "rtsp":
            self.rtsp = RtspSource(cfg.rtsp_url, cfg.rtsp_transport, name="camera")
            receiver = self.rtsp
        assert receiver is not None
        self.receiver = receiver
        self.watcher = watcher
        self.publisher = publisher
        self.cues = cues
        self.mirrors = SatelliteMirrors(mirrors, cfg.vban_receive_multicast_interface)
        self.vban_sender: Optional[VbanSender] = None
        self.media_output: Optional[MediaPlayerOutput] = None
        self.mic_mute: Optional[MicMute] = None
        self.followup = FollowupSettings(
            enabled=cfg.followup_enabled, beep=cfg.followup_beep,
            timeout_s=cfg.followup_timeout_s,
            beep_latency_s=_ms_to_s(cfg.followup_beep_latency_ms),
            mic_tail_s=cfg.mic_mute_tail_ms / 1000,
            beep_output=cfg.followup_beep_output,
            stt_timeout_s=cfg.stt_timeout_s,
            background_words=cfg.background_words,
        )
        self.end_of_speech = EndOfSpeechSettings(
            enabled=cfg.end_of_speech_enabled, silence_ms=cfg.end_of_speech_silence_ms,
            min_listen_ms=cfg.end_of_speech_min_listen_ms,
            max_listen_ms=cfg.max_listen_ms,
        )
        # Last values of the satellite's HA microphone entities (if followed)
        self.ha_mic: Optional[HaMicSettings] = None
        self.mic_filter = MicFilter(*self.mic_settings())
        # Calibration: live levels before / after the app's processing, and
        # recordings (copies of the received audio, in memory)
        self.meter_in = LevelMeter()
        self.meter_out = LevelMeter()
        self.mic_filter.output_meter = self.meter_out
        self._recordings: list[bytearray] = []
        # Live copies of the received audio (calibration's wake word test)
        self._taps: list[Callable[[bytes], None]] = []
        self._converter = WyomingConverter()
        self.mic_feed = MicFeed()
        self.clip_recorder: Optional[ClipRecorder] = None  # wake word clips (if on)
        self.handlers: weakref.WeakSet[VbanSatelliteHandler] = weakref.WeakSet()
        self.task: Optional[asyncio.Task] = None
        self.started_at = 0.0
        # Microphone level from the received VBAN packets
        # (time, level dB without DC, DC offset / full scale) per packet
        self._levels: collections.deque[tuple[float, float, float]] = collections.deque()
        self.last_packet_at = 0.0
        self._stream = cfg.vban_receive_stream_name  # subscribed to
        self._platforms: dict[str, str] = {}  # media_player -> integration
        self.on_question: Optional[Callable[[str], None]] = None  # (set by the app)
        # Deaf watchdog: speech heard since the last wake word (bursts of
        # level well above the background after a quiet second)
        self.last_detection_at = time.monotonic()
        self._speech_bursts = 0
        self._burst_on = False
        self._quiet_since = -math.inf
        self._floor_db: Optional[float] = None
        self._floor_at = -math.inf
        self._deaf_warned = False

    # Lifecycle

    def start(self) -> asyncio.Task:
        self.mirrors.open()
        self._subscribe()
        if self.rtsp is not None:
            self._rtsp_task = asyncio.create_task(self._run_rtsp())
            self._rtsp_task.add_done_callback(_log_task_failure("Camera stream reader"))
        self.task = asyncio.create_task(self._run())
        return self.task

    async def _run_rtsp(self) -> None:
        SATELLITE_NAME.set(self.cfg.name)
        assert self.rtsp is not None
        await self.rtsp.run()

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self._rtsp_task is not None:
            assert self.rtsp is not None
            self.rtsp.stop()
            self._rtsp_task.cancel()
            await asyncio.gather(self._rtsp_task, return_exceptions=True)
            self._rtsp_task = None
        self._unsubscribe()
        await self.mirrors.close()

    def _subscribe(self) -> None:
        stream = self._stream = self.cfg.vban_receive_stream_name
        self.receiver.subscribe(self._on_packet, stream)
        for raw in self.mirrors.mic_received:
            self.receiver.subscribe(raw.on_packet, stream)

    def _unsubscribe(self) -> None:
        self.receiver.unsubscribe(self._on_packet)
        for raw in self.mirrors.mic_received:
            self.receiver.unsubscribe(raw.on_packet)

    async def _run(self) -> None:
        """Run until cancelled (former run_satellite)."""
        cfg = self.cfg
        SATELLITE_NAME.set(cfg.name)
        if self.rtsp is not None:
            _LOGGER.info(
                "Starting: Wyoming port %d, microphone from camera stream %s",
                cfg.wyoming_port, mask_url(cfg.rtsp_url),
            )
        else:
            _LOGGER.info(
                "Starting: Wyoming port %d, VBAN receive port %d stream '%s'",
                cfg.wyoming_port, cfg.vban_receive_port,
                cfg.vban_receive_stream_name or "<any>",
            )
        if cfg.tts_output == "none":
            _LOGGER.info("  No response output: responses are not played")

        if cfg.tts_vban_enabled and cfg.tts_output != "none":
            self.vban_sender = VbanSender(
                address=cfg.tts_vban_address,
                port=cfg.tts_vban_port,
                mode=cfg.tts_vban_mode,
                stream_name=cfg.tts_vban_stream_name,
                volume=cfg.tts_vban_volume,
                batch_packets=cfg.tts_vban_batch_packets,
                multicast_interface=cfg.vban_receive_multicast_interface,
            )
            _LOGGER.info(
                "  TTS VBAN: mode=%s address=%s:%d stream=%s volume=%.2f batch=%d",
                cfg.tts_vban_mode, cfg.tts_vban_address, cfg.tts_vban_port,
                cfg.tts_vban_stream_name, cfg.tts_vban_volume,
                cfg.tts_vban_batch_packets,
            )

        if cfg.tts_output == "media_player":
            http_host = cfg.tts_http_host or detect_local_ip()
            self.media_output = MediaPlayerOutput(
                entity_id=cfg.tts_media_player,
                http_host=http_host,
                http_port=cfg.tts_http_port,
            )
            self.media_output.state_watcher = self.watcher
            self.media_output.end_margin_s = cfg.tts_end_margin_ms / 1000
            # Shared by all connections of this satellite
            self.mic_mute = MicMute(
                tail_s=cfg.mic_mute_tail_ms / 1000,
                # While a response is being received (then its length, see
                # MicMute.playing)
                max_muted_s=MicMute.MAX_PLAYBACK_S,
            )
            _LOGGER.info(
                "  TTS output: media_player %s (HTTP %s:%d)%s, mic muted during "
                "playback + %d ms",
                cfg.tts_media_player, http_host, cfg.tts_http_port,
                ", VBAN fallback" if self.vban_sender else "", cfg.mic_mute_tail_ms,
            )

        self._log_settings()
        satellite_info = make_satellite_info(name=cfg.name)

        # Handler factory — creates a new handler per connection
        def handler_factory(reader, writer):
            handler = VbanSatelliteHandler(
                reader=reader,
                writer=writer,
                satellite_info=satellite_info,
                vban_receiver=self.mic_feed,
                vban_sender=self.vban_sender,
                media_output=self.media_output,
                mic_mute=self.mic_mute,
                followup=self.followup,
                end_of_speech=self.end_of_speech,
                on_question=lambda name=cfg.name: (
                    self.on_question(name) if self.on_question else None),
                on_detection=self.note_detection,
                exchange_publisher=self.publisher,
                satellite_name=cfg.name,
                mic_label="RTSP" if self.rtsp is not None else "VBAN",
                mic_filter=self.mic_filter,
                waiting_cues=self.cues,
                debug_mirrors=self.mirrors,
                clip_recorder=lambda: self.clip_recorder,
            )
            self.handlers.add(handler)
            return handler

        server: Optional[AsyncServer] = None
        registered = False
        keep_awake: Optional[asyncio.Task] = None
        try:
            if self.vban_sender:
                self.vban_sender.open()

            if self.media_output:
                try:
                    await self.media_output.start()
                except OSError as err:
                    raise ConfigError(
                        f"Cannot start TTS HTTP server on port {cfg.tts_http_port}: {err}"
                    ) from err
                keep_awake = asyncio.create_task(self._keep_cast_awake())
                keep_awake.add_done_callback(_log_task_failure("Cast keep awake"))

            server = AsyncServer.from_uri(f"tcp://0.0.0.0:{cfg.wyoming_port}")
            await server.start(handler_factory)
            _LOGGER.info("Wyoming server listening on tcp://0.0.0.0:%d", cfg.wyoming_port)

            # Register via Zeroconf so HA auto-discovers the satellite.
            # Build a unique name per satellite (name + port) so multiple
            # satellites on the same host don't collide on the default MAC name.
            # Discovery is a convenience: without it (no multicast route
            # yet, name conflict) the satellite still works once added.
            try:
                service = await self.discovery.register(
                    _build_zeroconf_name(cfg.name, cfg.wyoming_port), cfg.wyoming_port,
                )
                registered = True
                _LOGGER.info("Zeroconf registered: %s on port %d", service, cfg.wyoming_port)
            except Exception as err:  # noqa: BLE001 - any failure: serve anyway
                _LOGGER.warning(
                    "Zeroconf registration failed (%s): Home Assistant won't discover "
                    "this satellite by itself, add it with the Wyoming integration "
                    "(host of this app, port %d)", str(err) or type(err).__name__, cfg.wyoming_port,
                )
                report_problem(f"{cfg.name} : découverte Zeroconf impossible ({err})")

            # Serve until cancelled. Not server.run(): cancelling serve_forever()
            # awaits Server.wait_closed(), which can hang on Python 3.12.
            await asyncio.Future()
        finally:
            if keep_awake is not None:
                keep_awake.cancel()
                await asyncio.gather(keep_awake, return_exceptions=True)
            if server is not None:
                await server.stop()

            # Close VBAN sender (cancels drain task, closes socket)
            if self.vban_sender:
                await self.vban_sender.close()

            if self.media_output:
                await self.media_output.stop()

            # Unregister Zeroconf service
            if registered:
                await self.discovery.unregister(cfg.wyoming_port)
                _LOGGER.debug("Zeroconf unregistered")

    # Cast keep awake

    KEEP_AWAKE_EVERY_S = 240.0  # Cast closes its app after 5 min idle
    # 0.5 s at 22050 Hz, the format of the responses and sounds Cast plays
    # fine. The former 0.2 s at 16 kHz of pure zeros failed to load every
    # time on a Nest Mini ("Failed to cast media", 530 times in 36 h). A
    # ±1 LSB pattern (-90 dBFS, inaudible) instead of digital zero.
    SILENCE_WAV = build_wav(b"\x01\x00\xff\xff" * (22050 // 4), 22050, 2, 1)

    async def _keep_cast_awake(self) -> None:
        """media_player.keep_awake: a short silence every 4 min while the
        satellite is idle, so the Cast app stays open (reopening it delays
        the next response by seconds). Never over something else playing."""
        while True:
            await asyncio.sleep(self.KEEP_AWAKE_EVERY_S)
            output = self.media_output
            if output is None or not self.cfg.tts_keep_awake or self.watcher is None:
                continue
            if any(h.busy for h in list(self.handlers)) or (
                self.mic_mute is not None and self.mic_mute.is_muted()
            ):
                continue
            state = await self.watcher.state_of(output.entity_id)
            # Not over the user's music (playing, paused) nor an unreachable
            # one. "off" is a Cast app closed; for a TV or an amplifier it
            # would turn it on
            if state == "off" and not await self._is_cast(output.entity_id):
                state = "off (not a Cast speaker)"
            if state not in ("idle", "off"):
                _LOGGER.debug("Keep awake skipped: %s is %s", output.entity_id, state)
                continue
            if await output.play(output.publish(self.SILENCE_WAV)):
                _LOGGER.debug("Keep awake: silence played on %s (was %s)",
                              output.entity_id, state)

    async def _is_cast(self, entity_id: str) -> bool:
        """The media_player comes from HA's Cast integration (cached)."""
        cached = self._platforms.get(entity_id)
        if cached is None:
            assert self.watcher is not None
            try:
                entry = await self.watcher.call(
                    {"type": "config/entity_registry/get", "entity_id": entity_id})
            except (HaUnavailable, HaCommandError):
                return False  # asked again next time
            cached = self._platforms[entity_id] = (entry or {}).get("platform", "")
        return cached == "cast"

    # Deaf watchdog

    SPEECH_ABOVE_FLOOR_DB = 15.0
    DEAF_MIN_BURSTS = 3

    def _track_speech(self, now: float, level: float) -> None:
        if now - self._floor_at >= 1.0:  # background: sorted once a second
            levels = sorted(entry[1] for entry in self._levels)
            self._floor_db = levels[len(levels) // 10] if levels else None
            self._floor_at = now
        if self._floor_db is None:
            return
        if level > max(self._floor_db, -70.0) + self.SPEECH_ABOVE_FLOOR_DB:
            if not self._burst_on and now - self._quiet_since >= 1.0:
                self._speech_bursts += 1
            self._burst_on = True
        elif self._burst_on:
            self._burst_on = False
            self._quiet_since = now

    def note_detection(self) -> None:
        self.last_detection_at = time.monotonic()
        self._speech_bursts = 0
        self._deaf_warned = False

    def check_deaf(self, minutes: int) -> None:
        """Speech heard several times but no wake word for `minutes`: warn
        (no automatic reset)."""
        if minutes <= 0 or self._deaf_warned:
            return
        if (time.monotonic() - self.last_detection_at >= minutes * 60
                and self._speech_bursts >= self.DEAF_MIN_BURSTS):
            self._deaf_warned = True
            token = SATELLITE_NAME.set(self.cfg.name)
            try:
                _LOGGER.warning(
                    "No wake word for %d min although speech was heard %d times: the "
                    "satellite may be deaf (toggle Muet in Home Assistant to reset it)",
                    minutes, self._speech_bursts,
                )
            finally:
                SATELLITE_NAME.reset(token)

    def in_exchange(self) -> bool:
        """Listening after the wake word, thinking or answering."""
        return any(h.in_exchange for h in list(self.handlers))

    def speech_floor_db(self) -> Optional[float]:
        """Background noise seen by the end of speech (latest connection)."""
        for handler in list(self.handlers):
            if handler.is_streaming and handler.end_of_speech_floor_db is not None:
                return round(handler.end_of_speech_floor_db, 1)
        return None

    def mic_settings(self) -> tuple[str, bool, float, float]:
        """(noise suppression, auto gain, volume, auto gain target dBFS): the
        app's settings, or the HA entities' last valid values if followed."""
        cfg = self.cfg
        noise, auto_gain = cfg.mic_noise_suppression, cfg.mic_auto_gain
        volume, target = cfg.mic_volume, cfg.mic_auto_gain_target_db
        ha = self.ha_mic if cfg.mic_follow_ha else None
        if ha is not None:
            if ha.volume is not None:
                volume = ha.volume
            if ha.noise_suppression is not None:
                noise = ha.noise_suppression
            if ha.auto_gain is not None:
                auto_gain, target = auto_gain_settings(ha.auto_gain)
        return noise, auto_gain, volume, target

    def set_ha_mic(self, settings: Optional[HaMicSettings]) -> None:
        """New values of the HA entities: applied at once if followed."""
        self.ha_mic = settings
        if not self.cfg.mic_follow_ha or settings is None:
            return
        before = self.mic_settings_applied()
        self.mic_filter.configure(*self.mic_settings())
        if self.mic_settings_applied() == before:
            return
        token = SATELLITE_NAME.set(self.cfg.name)
        try:
            _LOGGER.info("HA → microphone: %s", self._describe_mic())
        finally:
            SATELLITE_NAME.reset(token)

    def mic_settings_applied(self) -> tuple[str, bool, float, float]:
        f = self.mic_filter
        return f.noise_suppression, f.auto_gain, f.volume, f.auto_gain_target_db

    def _describe_mic(self) -> str:
        noise, auto_gain, volume, target = self.mic_settings_applied()
        return "volume %.2f, auto gain %s, noise suppression %s" % (
            volume, f"{target:.0f} dBFS" if auto_gain else "off", noise,
        )

    def _log_settings(self) -> None:
        cfg = self.cfg
        _LOGGER.info(
            "  Announcements: listen end %s, thinking %s (after %d ms), search %s, "
            "vision %s",
            cfg.listen_end_mode, cfg.thinking_mode, cfg.thinking_delay_ms,
            cfg.search_mode, cfg.vision_mode,
        )
        _LOGGER.info(
            "  Microphone: %s%s", self._describe_mic(),
            " (following the Home Assistant entities)" if cfg.mic_follow_ha else "",
        )
        if cfg.followup_enabled:
            latency = (f"{cfg.followup_beep_latency_ms} ms"
                       if cfg.followup_beep_latency_ms is not None else "default")
            beep = (f"on {cfg.followup_beep_output}, latency {latency}"
                    if cfg.followup_beep else "off")
            followup = f"on (beep {beep}, timeout={cfg.followup_timeout_s}s)"
        else:
            followup = "off"
        _LOGGER.info("  Follow-up without wake word: %s", followup)
        _LOGGER.info(
            "  End of speech by the app: %s",
            f"on (silence {cfg.end_of_speech_silence_ms} ms, minimum listening "
            f"{cfg.end_of_speech_min_listen_ms} ms)" if cfg.end_of_speech_enabled
            else "off (Home Assistant's)",
        )
        _LOGGER.info(
            "  Maximum listening: %s",
            f"{cfg.max_listen_ms} ms" if cfg.max_listen_ms else "off",
        )
        if cfg.tts_output == "media_player":
            _LOGGER.info(
                "  Media player %s: end margin %d ms, keep awake %s",
                cfg.tts_media_player, cfg.tts_end_margin_ms,
                "on" if cfg.tts_keep_awake else "off",
            )

    # Live changes

    async def update(
        self, cfg: SatelliteConfig, cues: WaitingCues, mirrors: list[DebugMirror],
    ) -> None:
        """Apply settings that don't need a restart (see RESTART_FIELDS)."""
        self.cfg = cfg
        if self.vban_sender is not None:
            self.vban_sender.address = cfg.tts_vban_address
            self.vban_sender.port = cfg.tts_vban_port
            self.vban_sender.stream_name = cfg.tts_vban_stream_name
            self.vban_sender.volume = cfg.tts_vban_volume
        if self.media_output is not None:
            self.media_output.entity_id = cfg.tts_media_player
            self.media_output.end_margin_s = cfg.tts_end_margin_ms / 1000
        if self.mic_mute is not None:
            self.mic_mute.tail_s = cfg.mic_mute_tail_ms / 1000
        if not cfg.mic_follow_ha:
            self.ha_mic = None  # read again if followed later
        self.mic_filter.configure(*self.mic_settings())
        # Handlers hold this object: its content changes
        self.end_of_speech.enabled = cfg.end_of_speech_enabled
        self.end_of_speech.silence_ms = cfg.end_of_speech_silence_ms
        self.end_of_speech.min_listen_ms = cfg.end_of_speech_min_listen_ms
        self.end_of_speech.max_listen_ms = cfg.max_listen_ms
        self.followup.beep = cfg.followup_beep
        self.followup.timeout_s = cfg.followup_timeout_s
        if self.followup.enabled != cfg.followup_enabled:
            # Each connection switches at a safe moment (between exchanges)
            self.followup.enabled = cfg.followup_enabled
            for handler in list(self.handlers):
                handler.followup_changed()
        self.followup.beep_latency_s = _ms_to_s(cfg.followup_beep_latency_ms)
        self.followup.mic_tail_s = cfg.mic_mute_tail_ms / 1000
        self.followup.beep_output = cfg.followup_beep_output
        self.followup.stt_timeout_s = cfg.stt_timeout_s
        self.followup.background_words = cfg.background_words
        # Handlers hold this object: change its content
        for field in dataclasses.fields(WaitingCues):
            setattr(self.cues, field.name, getattr(cues, field.name))
        # Only when changed: meanwhile the microphone's packets are lost
        if mirrors != self.mirrors.config or cfg.vban_receive_stream_name != self._stream:
            self._unsubscribe()
            if mirrors != self.mirrors.config:
                await self.mirrors.reconfigure(mirrors)
            self._subscribe()
        token = SATELLITE_NAME.set(cfg.name)
        try:
            _LOGGER.info("Settings applied without restart")
            self._log_settings()
        finally:
            SATELLITE_NAME.reset(token)

    # Status and tests

    def _on_packet(self, packet: VbanPacket) -> None:
        """Microphone level of each packet, without its DC offset (a constant
        shift, common on ESP32 microphones, that isn't heard)."""
        now = time.monotonic()
        self.last_packet_at = now
        # Converted once, for the levels, the calibration and HA (any VBAN
        # format: measured on the 16-bit audio)
        pcm16 = self._converter.convert(packet)
        for recording in self._recordings:
            recording.extend(pcm16)
        for tap in tuple(self._taps):
            try:
                tap(pcm16)
            except Exception:  # noqa: BLE001 - never at the expense of HA's stream
                _LOGGER.exception("Calibration audio tap failed: removed")
                self._taps.remove(tap)
        if pcm16:
            # Measured once (level and vu-meter) without the DC offset; the
            # peak comes from the extremes, no zero buffer is allocated
            dc = audioop.avg(pcm16, 2)
            low, high = audioop.minmax(pcm16, 2)
            if dc and -32768 <= low - dc and high - dc <= 32767:
                centered = audioop.bias(pcm16, 2, -dc)  # (wraps around otherwise)
            elif dc:
                centered = audioop.add(pcm16, audioop.bias(bytes(len(pcm16)), 2, -dc), 2)
            else:
                centered = pcm16
            rms = audioop.rms(centered, 2)
            peak = min(32767, max(high - dc, dc - low))
            self.meter_in.add_measured(
                len(pcm16) // 2, rms, peak,
                calibration_clipped(pcm16) if max(high, -low) >= CLIP_THRESHOLD else 0,
            )
            level = _db(rms / 32768)
            self._levels.append((now, level, abs(dc) / 32768))
            self._track_speech(now, level)
        self._expire_levels(now)
        self.mic_feed.dispatch(packet, pcm16)

    def _expire_levels(self, now: float) -> None:
        while self._levels and now - self._levels[0][0] > self.STATS_WINDOW_S:
            self._levels.popleft()

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        self._expire_levels(now)
        recent = [db for t, db, _ in self._levels if now - t <= self.LEVEL_WINDOW_S]
        levels = sorted(db for _, db, _ in self._levels)
        dc = sum(d for _, _, d in self._levels) / len(self._levels) if self._levels else 0.0
        return {
            "name": self.cfg.name,
            "running": self.task is not None and not self.task.done(),
            "ha_connected": any(h.ha_ready for h in self.handlers),
            "streaming": any(h.is_streaming for h in self.handlers),
            # Now (peak over 1 s), and over the last STATS_WINDOW_S: noise
            # floor (quietest moments) and loudest moment (e.g. a voice)
            "mic_level_db": round(max(recent), 1) if recent else None,
            "noise_floor_db": round(levels[len(levels) // 10], 1) if levels else None,
            "peak_db": round(levels[-1], 1) if levels else None,
            "dc_offset_db": round(_db(dc), 1) if self._levels else None,
            # Level now and background noise after noise suppression / auto
            # gain (if on)
            "filtered_level_db": (
                self.mic_filter.level_db() if self.mic_filter.active else None
            ),
            "filtered_noise_floor_db": (
                self.mic_filter.noise_floor_db() if self.mic_filter.active else None
            ),
            "filter_bypassed": self.mic_filter.bypassed,
            # Microphone settings applied, and where they come from
            "mic_settings": dict(zip(
                ("noise_suppression", "auto_gain", "volume", "auto_gain_target_db"),
                self.mic_settings_applied(),
            )) | {
                "source": "home_assistant" if self.cfg.mic_follow_ha else "app",
            },
            "last_packet_s": round(now - self.last_packet_at, 1) if self.last_packet_at else None,
            "output": self.cfg.tts_output,
        }

    async def record(
        self, seconds: float, tap: Optional[Callable[[bytes], None]] = None,
    ) -> bytes:
        """Copy of the received microphone audio (16 kHz mono 16-bit) for
        `seconds`; the stream to HA goes on. tap(pcm) also gets each packet
        as it arrives."""
        recording = bytearray()
        self._recordings.append(recording)
        if tap is not None:
            self._taps.append(tap)
        try:
            await asyncio.sleep(seconds)
        finally:
            # By identity: two recordings of the same audio are equal
            self._recordings = [r for r in self._recordings if r is not recording]
            self._taps = [t for t in self._taps if t is not tap]
        return bytes(recording)

    async def test(self, signal: str) -> list[str]:
        """Play an announcement (or the follow-up beep) on the outputs."""
        if signal == "followup_beep":
            items = [(Cue(make_beep(22050), 22050), "follow-up beep")]
        else:
            announcement = getattr(self.cues, signal, None)
            if announcement is None:
                return []
            items = announcement.cues()
        played = []
        for cue, label in items:
            if not await self._play(cue):
                break
            played.append(label)
        return played

    async def _play(self, cue: Cue) -> bool:
        if self.media_output is not None:
            url = self.media_output.publish(
                build_wav(cue.pcm, cue.rate, cue.width, cue.channels)
            )
            if await self.media_output.play(url):
                await asyncio.sleep(cue.duration + VbanSatelliteHandler.CUE_CAST_START_S)
                return True
        if self.vban_sender is not None:
            try:
                self.vban_sender.send(
                    cue.pcm, sample_rate=cue.rate, width=cue.width, channels=cue.channels,
                )
            except (audioop.error, ValueError) as err:
                _LOGGER.warning("Test sound not sent: %s", err)
                return False
            await asyncio.sleep(cue.duration + 0.1)
            return True
        return False


def _db(ratio: float) -> float:
    """Level relative to full scale in dB (floor: -90 dB, about one 16-bit step)."""
    return 20 * math.log10(max(ratio, 3e-5))


class AppRuntime:
    """Everything running for one configuration: VBAN receivers, satellites,
    HA WebSocket, announcement phrases and debug copies.

    apply() changes the configuration without restarting the app, touching
    only what changed.
    """

    STARTUP_CHECK_S = 1.5  # a satellite failing to start does so by then
    # A satellite stopping on its own is started again after these delays
    # (the next one each time it fails again within STABLE_S)
    RESTART_DELAYS_S = (5.0, 10.0, 30.0, 60.0)
    STABLE_S = 60.0

    def __init__(
        self, cache_dir: str, clips_root: str = "/data/wake_clips",
        clips_inbox: str = "/share/wakeforge/inbox",
    ):
        self.cache_dir = cache_dir
        self.clips_root = clips_root
        self.clips_inbox = clips_inbox
        self.clip_store: Optional[ClipStore] = None
        self._review_notified = 0  # queue size last notified (0: none shown)
        self._review_task: Optional[asyncio.Task] = None
        self._ingress_path: Optional[str] = None
        self.supervisor_url = "http://supervisor"
        self.options: Optional[AppOptions] = None
        # A satellite or receiver stopped on its own (outside a change)
        self.fatal = asyncio.Event()
        self.failure = ""
        self._changing = False
        # Tasks being stopped on purpose: their end isn't a failure
        self._expected_stops: set[asyncio.Task] = set()
        self._change_failed = asyncio.Event()
        # One configuration change at a time (double click, calibration
        # applying while the editor saves)
        self.change_lock = asyncio.Lock()
        self._receivers: dict[int, VbanReceiver] = {}
        self._receiver_tasks: dict[int, asyncio.Task] = {}
        self._runners: dict[str, SatelliteRunner] = {}
        self._restarts: dict[str, int] = {}  # failures in a row, by satellite
        self._restart_tasks: dict[str, asyncio.Task] = {}
        self._phrases: Optional[PhraseRegistry] = None
        self._phrase_tasks: dict[int, asyncio.Task] = {}  # id(phrase) -> task
        self._used_phrases: list[TtsPhrase] = []
        self._watcher: Optional[HaStateWatcher] = None
        self._watcher_task: Optional[asyncio.Task] = None
        self._ha_audio: Optional[HaAudioSync] = None
        self.ha_ws_url = SUPERVISOR_WS_URL
        self.discovery = Discovery()  # one mDNS responder for all satellites
        self._deaf_task: Optional[asyncio.Task] = None
        self.prewarmer = Prewarmer(
            lambda: self._watcher, lambda: self._runners,
            lambda: self.options.prewarm_idle_minutes if self.options else 0,
        )
        self.vision_cropper = VisionCropper(lambda: self._watcher)
        self.publisher = ExchangePublisher(False, None)

    @property
    def phrases(self) -> list[TtsPhrase]:
        return [p for p in (self._phrases.phrases if self._phrases else [])
                if id(p) in self._phrase_tasks]

    @property
    def runners(self) -> dict[str, SatelliteRunner]:
        return self._runners

    # Building blocks

    @staticmethod
    def _needs_watcher(options: AppOptions, cues: dict[str, WaitingCues]) -> bool:
        return bool(
            options.publish_exchanges
            or any(s.tts_output == "media_player" for s in options.satellites)
            or any(s.mic_follow_ha or s.followup_enabled for s in options.satellites)
            or options.wake_clips_enabled
            or options.prewarm_idle_minutes > 0
            or any(c.search or c.vision for c in cues.values())
        )

    @staticmethod
    def _media_players(options: AppOptions) -> list[str]:
        return [s.tts_media_player for s in options.satellites if s.tts_output == "media_player"]

    def _build_cues(self, options: AppOptions) -> dict[str, WaitingCues]:
        """Announcements of each satellite; reuses the known phrases."""
        registry = PhraseRegistry(
            self.cache_dir, options.announcements_tts_engine,
            options.announcements_tts_voice,
        )
        if self._phrases is not None:  # keep synthesized phrases
            registry._phrases.update(self._phrases._phrases)
        self._phrases = registry
        return {sat.name: _waiting_cues(sat, registry) for sat in options.satellites}

    def _sync_phrases(self, cues: dict[str, WaitingCues], clean: bool = True) -> None:
        """Synthesize the phrases in use, drop the others (their cache
        files too unless clean is False: see _clean_up)."""
        used = {}
        for sat_cues in cues.values():
            for field in dataclasses.fields(WaitingCues):
                announcement = getattr(sat_cues, field.name)
                if isinstance(announcement, Announcement) and announcement.phrase:
                    used[id(announcement.phrase)] = announcement.phrase
        for key in list(self._phrase_tasks):
            if key not in used:
                self._phrase_tasks.pop(key).cancel()
        for key, phrase in used.items():
            if key not in self._phrase_tasks:
                self._phrase_tasks[key] = asyncio.create_task(phrase.run())
                self._phrase_tasks[key].add_done_callback(
                    _log_task_failure(f"Phrase synthesis « {phrase.text} »"))
        if self._phrases is not None:
            self._phrases._phrases = {
                k: p for k, p in self._phrases._phrases.items() if id(p) in used
            }
        self._used_phrases = list(used.values())
        if clean:
            remove_stale_phrases(self._used_phrases, self.cache_dir)

    async def _set_watcher(self, needed: bool, options: AppOptions) -> None:
        """Start or stop the HA WebSocket and attach it to the satellites.

        One HA WebSocket for the app: follows the media_players used for TTS
        output, publishes voice exchanges, receives jarvis_* events.
        """
        if needed and self._watcher is None:
            self._watcher = HaStateWatcher(self._media_players(options), self.ha_ws_url)
            # Internet search / camera look started (fired by the
            # demander_ia_externe / regarder_la_camera scripts)
            self._watcher.add_event_listener("jarvis_recherche", notify_search)
            self._watcher.add_event_listener("jarvis_vision", notify_vision)
            # "That wasn't for you": the satellite's last wake word clip is false
            self._watcher.add_event_listener("jarvis_faux_declenchement", self._on_false_wake)
            # Warm the conversation agent with each satellite's context
            self._watcher.add_event_listener(PREWARM_EVENT, self.prewarmer.on_event)
            # Camera photo cropped around the person (regarder_la_camera)
            self._watcher.add_event_listener(VISION_CROP_EVENT, self.vision_cropper.on_event)
            self._ha_audio = HaAudioSync(self._watcher, self._on_ha_mic, self._on_assist_state)
            self._watcher_task = asyncio.create_task(self._watcher.run())
            self._watcher_task.add_done_callback(_log_task_failure("HA WebSocket"))
        elif not needed and self._watcher is not None:
            assert self._watcher_task is not None
            self._close_ha_audio()
            self._watcher_task.cancel()
            await asyncio.gather(self._watcher_task, return_exceptions=True)
            self._watcher = None
            self._watcher_task = None
        elif self._watcher is not None:
            await self._watcher.set_entity_ids(self._media_players(options))
        if self._ha_audio is not None:
            self._ha_audio.set_satellites(
                [s.name for s in options.satellites if s.mic_follow_ha],
                [s.name for s in options.satellites if s.followup_enabled],
            )
        self.publisher.watcher = self._watcher
        for runner in self._runners.values():
            runner.watcher = self._watcher
            if runner.media_output is not None:
                runner.media_output.state_watcher = self._watcher

    # Wake word clips

    async def _sync_clips(self, options: AppOptions, purge: bool = True) -> None:
        """Open (or close) the clip store, give each satellite its recorder
        (purged with the new limits unless purge is False: see _clean_up)."""
        if not options.wake_clips_enabled:
            self.clip_store = None
        elif self.clip_store is None:
            try:
                # (reads every clip's description: not in the event loop)
                self.clip_store = await asyncio.to_thread(
                    ClipStore,
                    self.clips_root, self.clips_inbox,
                    options.wake_clips_retention_days, options.wake_clips_max,
                    # (called from the thread writing a clip, too)
                    on_change=lambda store, loop=asyncio.get_running_loop():
                        loop.call_soon_threadsafe(self._clips_changed, store),
                )
            except OSError as err:
                _LOGGER.error("Wake word clips not kept: %s", err)
                report_problem(f"Extraits du mot-clé désactivés : {err}")
        else:
            self.clip_store.retention_days = options.wake_clips_retention_days
            self.clip_store.max_clips = options.wake_clips_max
            if purge:
                await asyncio.to_thread(self.clip_store.purge)
        for runner in self._runners.values():
            self._attach_clips(runner)
        # The review notification follows its option (and the clips' one)
        if self.clip_store is not None:
            self._clips_changed(self.clip_store)
        elif self._review_notified:
            self._review_notified = 0
            self._send_review_notification(0)

    def _attach_clips(self, runner: SatelliteRunner) -> None:
        if self.clip_store is None or not runner.cfg.wake_clips:
            runner.clip_recorder = None
        elif runner.clip_recorder is None or runner.clip_recorder.store is not self.clip_store:
            runner.clip_recorder = ClipRecorder(self.clip_store, runner.cfg.name)

    def _on_false_wake(self, data: dict[str, Any]) -> None:
        """"That wasn't for you": the satellite's last clip is flagged for
        the review; it is still to be listened to and validated by hand."""
        if self.clip_store is None:
            return
        try:
            clip = self.clip_store.report_false(str(data.get("satellite") or ""))
        except OSError as err:
            _LOGGER.error("Last wake word clip not flagged: %s", err)
            return
        if clip is not None:
            _LOGGER.info("Wake word clip %s (%s) reported false from Home Assistant: "
                         "to validate in the review", clip["id"], clip["satellite"])

    REVIEW_NOTIFY_ABOVE = 20
    REVIEW_NOTIFICATION_ID = "vban_satellite_wake_clips_review"

    def _clips_changed(self, store: ClipStore) -> None:
        """Optional HA notification while more than REVIEW_NOTIFY_ABOVE clips
        wait for their review (removed once back under it)."""
        if self.options is None:
            return
        count = len(store.review_queue()) if self.options.wake_clips_notify else 0
        if count > self.REVIEW_NOTIFY_ABOVE:
            if count != self._review_notified:
                self._review_notified = count
                self._send_review_notification(count)
        elif self._review_notified:
            # Under the threshold, or notifications turned off: removed
            self._review_notified = 0
            self._send_review_notification(0)

    def _send_review_notification(self, count: int) -> None:
        """One at a time, in order (a removal never overtaken by an older
        creation)."""
        previous = self._review_task

        async def send() -> None:
            if previous is not None:
                await asyncio.gather(previous, return_exceptions=True)
            await self._notify_review(count)

        self._review_task = asyncio.create_task(send())
        self._review_task.add_done_callback(_log_task_failure("Review notification"))

    async def _notify_review(self, count: int) -> None:
        watcher = self._watcher
        if watcher is None:
            return
        try:
            if count:
                link = await self._ingress_link()
                message = f"{count} extraits du mot-clé à revoir (onglet Mot-clé, mode Revue)."
                if link:
                    message += f" [Ouvrir VBAN Satellite]({link})"
                await watcher.call({
                    "type": "call_service", "domain": "persistent_notification",
                    "service": "create", "service_data": {
                        "notification_id": self.REVIEW_NOTIFICATION_ID,
                        "title": "Mot-clé : extraits à revoir", "message": message,
                    },
                })
            else:
                await watcher.call({
                    "type": "call_service", "domain": "persistent_notification",
                    "service": "dismiss",
                    "service_data": {"notification_id": self.REVIEW_NOTIFICATION_ID},
                })
        except (HaUnavailable, HaCommandError) as err:
            _LOGGER.debug("Review notification not sent: %s", err)

    async def _ingress_link(self) -> str:
        """The app's page in Home Assistant (/hassio/ingress/<slug>)."""
        if not self._ingress_path:  # unknown, or failed before: asked again
            self._ingress_path = ""
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        f"{self.supervisor_url}/addons/self/info",
                        headers={"Authorization": f"Bearer {os.environ.get('SUPERVISOR_TOKEN', '')}"},
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as resp:
                        slug = ((await resp.json(content_type=None)).get("data") or {}).get("slug")
                if slug:
                    self._ingress_path = f"/hassio/ingress/{slug}"
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, AttributeError) as err:
                _LOGGER.debug("App slug unknown: %s", err)
        return self._ingress_path

    def _close_ha_audio(self) -> None:
        if self._ha_audio is not None:
            self._ha_audio.close()
            self._ha_audio = None

    def _on_ha_mic(self, name: str, settings: HaMicSettings) -> None:
        if (runner := self._runners.get(name)) is not None:
            runner.set_ha_mic(settings)

    def _on_assist_state(self, name: str, state: str) -> None:
        if (runner := self._runners.get(name)) is not None:
            for handler in list(runner.handlers):
                handler.on_assist_state(state)

    def ha_mic_status(self, name: str) -> Optional[dict[str, Any]]:
        """Entities found and last synchronization of a satellite following HA."""
        return self._ha_audio.status(name) if self._ha_audio is not None else None

    async def write_ha_mic(self, name: str, values: dict[str, Any]) -> list[str]:
        """Write the satellite's HA microphone entities (calibration, see
        HaAudioSync.write); raises HaUnavailable or HaCommandError."""
        if self._ha_audio is None:
            raise HaUnavailable("not connected to Home Assistant")
        return await self._ha_audio.write(name, values)

    def _start_receiver(self, port: int, sat: SatelliteConfig) -> None:
        receiver = VbanReceiver(
            port=port, mode=sat.vban_receive_mode,
            multicast_group=sat.vban_receive_multicast_group,
            multicast_interface=sat.vban_receive_multicast_interface,
        )
        self._receivers[port] = receiver
        task = asyncio.create_task(receiver.run())
        task.add_done_callback(
            lambda t, port=port: self._on_task_done(t, f"VBAN receiver (port {port})")
        )
        self._receiver_tasks[port] = task

    async def _stop_receiver(self, port: int) -> None:
        self._receivers.pop(port).stop()
        task = self._receiver_tasks.pop(port)
        with self._expected_stop(task):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @contextlib.contextmanager
    def _expected_stop(self, task: Optional[asyncio.Task]) -> Iterator[None]:
        """While stopping this task: its end isn't a failure (its done
        callback runs before the stop's await returns)."""
        if task is None:
            yield
            return
        self._expected_stops.add(task)
        try:
            yield
        finally:
            self._expected_stops.discard(task)

    async def _stop_satellite(self, runner: SatelliteRunner) -> None:
        with self._expected_stop(runner.task):
            await runner.stop()

    def _start_runner(
        self, sat: SatelliteConfig, cues: WaitingCues, mirrors: list[DebugMirror],
    ) -> None:
        runner = SatelliteRunner(
            sat,
            self._receivers[sat.vban_receive_port] if sat.mic_source == "vban" else None,
            self._watcher, self.publisher, cues, mirrors, self.discovery,
        )
        self._runners[sat.name] = runner
        runner.on_question = self.prewarmer.question
        self._attach_clips(runner)
        if self._ha_audio is not None and sat.name in self._ha_audio.settings:
            runner.set_ha_mic(self._ha_audio.settings[sat.name])
        runner.started_at = time.monotonic()
        runner.start().add_done_callback(
            lambda t, name=sat.name: self._on_task_done(t, f"satellite '{name}'", name)
        )

    async def _stop_runner(self, name: str) -> None:
        await self._stop_satellite(self._runners.pop(name))

    def _on_task_done(self, task: asyncio.Task, what: str, satellite: str = "") -> None:
        """A satellite or receiver stopped: a failure unless we stopped it.

        While a change is applied, the change fails (and is rolled back).
        Otherwise a satellite is started again a bit later, alone; a
        receiver (they retry by themselves) stops the app.
        """
        if task in self._expected_stops or task.cancelled():
            return
        self.failure = f"{what} stopped ({task.exception() or 'no error'})"
        _LOGGER.error("%s", self.failure)
        report_problem(self.failure)
        if self._changing:
            self._change_failed.set()
        elif satellite and satellite in self._runners:
            self._restart_later(satellite)
        else:
            self.fatal.set()

    def _restart_later(self, name: str) -> None:
        runner = self._runners[name]
        if time.monotonic() - runner.started_at > self.STABLE_S:
            self._restarts[name] = 0
        attempt = self._restarts.get(name, 0)
        self._restarts[name] = attempt + 1
        delay = self.RESTART_DELAYS_S[min(attempt, len(self.RESTART_DELAYS_S) - 1)]
        _LOGGER.warning("Satellite '%s' is started again in %.0fs", name, delay)
        if (old := self._restart_tasks.get(name)) is not None:
            old.cancel()
        task = asyncio.create_task(self._restart_runner(name, runner, delay))
        self._restart_tasks[name] = task

        def done(task: asyncio.Task, name: str = name) -> None:
            if self._restart_tasks.get(name) is task:
                del self._restart_tasks[name]
            if not task.cancelled() and task.exception() is not None:
                exc = task.exception()
                _LOGGER.error("Satellite '%s' not started again: %s", name, exc,
                              exc_info=exc)
                report_problem(f"Satellite '{name}' pas redémarré : {exc}")

        task.add_done_callback(done)

    async def _restart_runner(self, name: str, failed: SatelliteRunner, delay: float) -> None:
        await asyncio.sleep(delay)
        async with self.change_lock:  # not in the middle of a change
            if self._runners.get(name) is not failed or self.options is None:
                return  # replaced or removed by a change meanwhile
            sat = next((s for s in self.options.satellites if s.name == name), None)
            if sat is None:
                return
            mirrors = validate_mirrors(self.options.debug_mirrors, self.options.satellites,
                                       quiet=True)
            del self._runners[name]
            await self._stop_satellite(failed)
            _LOGGER.info("Starting satellite '%s' again", name)
            self._start_runner(sat, failed.cues, [m for m in mirrors if m.satellite == name])

    # Whole configuration

    async def start(self, options: AppOptions) -> None:
        """Start everything for these (validated) options."""
        self.options = options
        logging.getLogger().setLevel(logging.DEBUG if options.debug_logging else logging.INFO)
        _LOGGER.info("Starting %d satellite(s)", len(options.satellites))
        self.prewarmer.start()
        if self._deaf_task is None:
            self._deaf_task = asyncio.create_task(self._watch_deaf())
        await self._sync_clips(options)
        cues = self._build_cues(options)
        self._sync_phrases(cues)
        remove_legacy_cache()

        await self._set_watcher(self._needs_watcher(options, cues), options)
        self.publisher.enabled = options.publish_exchanges
        _LOGGER.info(
            "Voice exchanges %s",
            "published as jarvis_echange events" if options.publish_exchanges
            else "not published",
        )

        # One VBAN receiver (one UDP socket) per port, shared by the
        # satellites on that port and routing packets by stream name.
        # validate() ensured they agree on mode / multicast group.
        for sat in options.satellites:
            if sat.mic_source == "vban" and sat.vban_receive_port not in self._receivers:
                self._start_receiver(sat.vban_receive_port, sat)

        mirrors = validate_mirrors(options.debug_mirrors, options.satellites)
        for sat in options.satellites:
            self._start_runner(
                sat, cues[sat.name], [m for m in mirrors if m.satellite == sat.name],
            )

    async def stop(self) -> None:
        """Stop everything (the app keeps running)."""
        try:
            for task in list(self._restart_tasks.values()):
                task.cancel()
            self._restart_tasks = {}
            for runner in list(self._runners.values()):
                await self._stop_satellite(runner)
            for task in self._phrase_tasks.values():
                task.cancel()
            await asyncio.gather(*self._phrase_tasks.values(), return_exceptions=True)
            self._close_ha_audio()
            if self._watcher_task is not None:
                self._watcher_task.cancel()
                await asyncio.gather(self._watcher_task, return_exceptions=True)
            for port in list(self._receivers):
                await self._stop_receiver(port)
            await self.discovery.close()  # (normally closed with its last service)
            await self.prewarmer.stop()
            if self._deaf_task is not None:
                self._deaf_task.cancel()
                await asyncio.gather(self._deaf_task, return_exceptions=True)
                self._deaf_task = None
        finally:
            self._runners = {}
            self._phrase_tasks = {}
            self._phrases = None
            self._watcher = None
            self._watcher_task = None
            self.publisher.watcher = None

    async def apply(self, options: AppOptions) -> tuple[Optional[str], list[str]]:
        """Apply new (validated) options, restarting only what must be.

        Returns (error, what was done). On error (e.g. a port in use), the
        previous options are restored.
        """
        done: list[str] = []

        async def change(new: AppOptions) -> None:
            await self._apply_changes(new, done)

        error = await self._change(options, change)
        return error, done

    async def _change(self, options: AppOptions, change) -> Optional[str]:
        async with self.change_lock:
            return await self._change_locked(options, change)

    async def _change_locked(self, options: AppOptions, change) -> Optional[str]:
        previous = self.options
        _LOGGER.info("Applying new configuration")
        self._changing = True
        self._change_failed.clear()
        try:
            try:
                await change(options)
            except Exception as err:  # noqa: BLE001 - restore whatever happened
                _LOGGER.exception("Error while applying the new configuration")
                self.failure = str(err) or type(err).__name__
                self._change_failed.set()
            try:
                await asyncio.wait_for(self._change_failed.wait(), self.STARTUP_CHECK_S)
            except asyncio.TimeoutError:
                _LOGGER.info("New configuration applied")
                await self._clean_up()
                return None
            error = self.failure
            _LOGGER.error("New configuration failed (%s): restoring the previous one", error)
            report_problem(f"Nouvelle configuration refusée ({error}) : précédente rétablie")
            if previous is None:
                await self.stop()
            elif not await self._roll_back(previous):
                # Couldn't restore piecemeal: everything again
                await self.stop()
                await self.start(previous)
            return error
        finally:
            self._changing = False

    DEAF_CHECK_S = 60.0

    async def _watch_deaf(self) -> None:
        """deaf_watchdog_minutes: warn about a satellite hearing speech but
        no wake word (see SatelliteRunner.check_deaf)."""
        while True:
            await asyncio.sleep(self.DEAF_CHECK_S)
            minutes = self.options.deaf_watchdog_minutes if self.options else 0
            for runner in list(self._runners.values()):
                runner.check_deaf(minutes)

    async def _clean_up(self) -> None:
        """A change is confirmed: clips beyond the new limits, phrases no
        longer used (files: not in the event loop)."""
        try:
            if self.clip_store is not None:
                await asyncio.to_thread(self.clip_store.purge)
            await asyncio.to_thread(remove_stale_phrases, self._used_phrases, self.cache_dir)
        except OSError as err:
            _LOGGER.error("Clean-up after the change: %s", err)

    async def _roll_back(self, previous: AppOptions) -> bool:
        """Back to the previous options, restarting only what differs or
        stopped (the satellites the change didn't touch keep running).
        False if that didn't work."""
        try:
            # What died is started again by the change below
            for port, task in list(self._receiver_tasks.items()):
                if task.done():
                    for name, runner in list(self._runners.items()):
                        if runner.receiver is self._receivers.get(port):
                            await self._stop_runner(name)
                    await self._stop_receiver(port)
            for name, runner in list(self._runners.items()):
                if runner.task is None or runner.task.done():
                    await self._stop_runner(name)
            self._change_failed.clear()
            await self._apply_changes(previous, [])
            try:
                await asyncio.wait_for(self._change_failed.wait(), self.STARTUP_CHECK_S)
            except asyncio.TimeoutError:
                return True
            _LOGGER.error("Restoring the previous configuration failed too: restarting all")
        except Exception:  # noqa: BLE001 - fall back to a full restart
            _LOGGER.exception("Error while restoring the previous configuration")
        return False

    async def _apply_changes(self, new: AppOptions, done: list[str]) -> None:
        old = self.options
        assert old is not None
        cues = self._build_cues(new)
        self.options = new
        logging.getLogger().setLevel(logging.DEBUG if new.debug_logging else logging.INFO)
        # Files are deleted once the change is confirmed (_clean_up): not
        # by a configuration that is refused and rolled back
        await self._sync_clips(new, purge=False)
        self.publisher.enabled = new.publish_exchanges
        self._sync_phrases(cues, clean=False)
        await self._set_watcher(self._needs_watcher(new, cues), new)

        old_sats = {s.name: s for s in old.satellites}
        new_sats = {s.name: s for s in new.satellites}
        restart = {
            name for name, sat in new_sats.items()
            if name in old_sats and needs_restart(old_sats[name], sat)
        }
        # Receivers whose port is no longer used, or whose mode/group changed
        # (their satellites restart with the new receiver)
        wanted = {}
        for sat in new.satellites:
            if sat.mic_source == "vban":
                wanted.setdefault(sat.vban_receive_port, sat)
        changed_ports = {
            port for port, receiver in self._receivers.items()
            if port not in wanted
            or (receiver.mode, receiver.multicast_group, receiver.multicast_interface)
            != (wanted[port].vban_receive_mode, wanted[port].vban_receive_multicast_group,
                wanted[port].vban_receive_multicast_interface)
        }
        restart |= {
            name for name, sat in old_sats.items()
            if name in new_sats and sat.mic_source == "vban"
            and sat.vban_receive_port in changed_ports
        }

        for name in list(self._runners):
            if name not in new_sats:
                await self._stop_runner(name)
                done.append(f"satellite '{name}' removed")
            elif name in restart:
                await self._stop_runner(name)
        for port in changed_ports:
            await self._stop_receiver(port)
        for port, sat in wanted.items():
            if port not in self._receivers:
                self._start_receiver(port, sat)

        mirrors = validate_mirrors(new.debug_mirrors, new.satellites)
        # Compared with the copies that were valid (an invalid one would
        # otherwise count as a change at every apply)
        valid_old = validate_mirrors(list(old.debug_mirrors), old.satellites, quiet=True)
        old_mirrors = {s.name: [m for m in valid_old if m.satellite == s.name]
                       for s in new.satellites}
        for sat in new.satellites:
            sat_mirrors = [m for m in mirrors if m.satellite == sat.name]
            if sat.name not in self._runners:
                self._start_runner(sat, cues[sat.name], sat_mirrors)
                done.append(
                    f"satellite '{sat.name}' restarted" if sat.name in old_sats
                    else f"satellite '{sat.name}' added"
                )
            else:
                runner = self._runners[sat.name]
                if dataclasses.asdict(runner.cfg) != dataclasses.asdict(sat) or (
                    [dataclasses.asdict(m) for m in sat_mirrors]
                    != [dataclasses.asdict(m) for m in old_mirrors[sat.name]]
                ) or cues[sat.name] != runner.cues:
                    await runner.update(sat, cues[sat.name], sat_mirrors)
                    self._attach_clips(runner)
                    done.append(f"satellite '{sat.name}' updated without restart")

    def status(self) -> dict[str, Any]:
        return {
            "satellites": [
                runner.status() | {"ha_mic": self.ha_mic_status(name)}
                if runner.cfg.mic_follow_ha else runner.status()
                for name, runner in self._runners.items()
            ],
            "ha_websocket": self._watcher.connected if self._watcher else None,
            "phrases": [
                {"text": p.text, "ready": p.cue is not None} for p in self.phrases
            ],
            "exchanges": list(self.publisher.history)[::-1],
            "problems": list(PROBLEMS)[::-1],
        }

