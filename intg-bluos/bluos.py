"""BluOS device wrapper using pyblu library."""

import asyncio
import errno
import logging
import time
import xml.etree.ElementTree as ET
from enum import StrEnum
from typing import Any
from urllib.parse import quote

import aiohttp
from config import BluOSDevice
from pyblu import Input, Player, Preset, Status, SyncStatus
from pyblu.errors import PlayerError, PlayerUnreachableError
from pyblu.parse import parse_status
from pyee.asyncio import AsyncIOEventEmitter
from yarl import URL as YarlURL

_LOG = logging.getLogger(__name__)

# Retry configuration
MIN_RECONNECT_DELAY = 1.0
MAX_RECONNECT_DELAY = 30.0
BACKOFF_FACTOR = 2.0

# Wake-up race handling: right after the Remote resumes, WiFi may not be routable
# yet ("Network is unreachable"). Retry such errors quickly for a short window
# instead of waiting for the regular backoff.
NETWORK_RETRY_WINDOW = 3.0
NETWORK_RETRY_DELAY = 0.05

# How long a command waits for a (re)connect before giving up with 503.
CONNECT_WAIT_FOR_COMMAND = 3.0

# Preset command prefixes
PRESET_LEGACY_PREFIX = "preset:"
PRESET_COMMAND_PREFIX = "PRESET_"

# Sleep timer steps in minutes. Each /Sleep call moves to the next step and
# wraps from 90 back to 0 (off), so any step is reached within len() calls.
SLEEP_TIMER_STEPS = (0, 15, 30, 45, 60, 90)

# <quality> values in /Status. Lossy streams report a bitrate in bit/s instead.
_QUALITY_LABELS: dict[str, str] = {
    "cd": "CD",
    "hd": "Hi-Res",
    "dolbyAudio": "Dolby Audio",
    "mqa": "MQA",
    "mqaAuthored": "MQA Studio",
}


_STATUS_EXTRA_TAGS: dict[str, str] = {
    "quality": "quality",
    "stream_format": "streamFormat",
    "service_name": "serviceName",
    "repeat": "repeat",
    "stream_url": "streamUrl",
    "queue_id": "pid",
}

# After we switch source, ignore reports of the old source for this long: a
# status that was already on its way must not undo the new preset name.
SOURCE_SWITCH_GRACE = 10.0


def parse_status_extras(body: bytes) -> dict[str, str]:
    """
    Read the /Status fields pyblu's ``Status`` does not expose.

    Keys: ``quality`` (cd, hd, mqa, … or a bitrate in bit/s), ``stream_format``
    (e.g. "FLAC 16/44.1"), ``service_name`` (display name, e.g. "TIDAL"),
    ``repeat`` (raw code, see ``_REPEAT_API_MAP``), ``stream_url`` (set for radio,
    equal to the url of the matching preset) and ``queue_id`` (id of the play
    queue; changes when another queue is loaded).
    Missing fields are "". Never raises: the extras are cosmetic and must not
    break a poll that pyblu already parsed successfully.
    """
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return dict.fromkeys(_STATUS_EXTRA_TAGS, "")
    status = root if root.tag == "status" else root.find(".//status")
    if status is None:
        status = root
    return {key: (status.findtext(tag) or "").strip() for key, tag in _STATUS_EXTRA_TAGS.items()}


def format_stream_quality(stream_format: str, quality: str) -> str:
    """
    Human-readable stream quality: the player's own format string when it
    reports one ("FLAC 16/44.1"), otherwise a label for ``<quality>``.
    """
    if stream_format:
        return stream_format
    if not quality:
        return ""
    if quality.isdigit():
        return f"{round(int(quality) / 1000)} kbps"
    return _QUALITY_LABELS.get(quality, quality)


class Events(StrEnum):
    """Events emitted by BluOSPlayer."""

    CONNECTING = "connecting"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    ERROR = "error"
    UPDATE = "update"
    PRESETS_CHANGED = "presets_changed"


class States(StrEnum):
    """Player states."""

    UNKNOWN = "UNKNOWN"
    UNAVAILABLE = "UNAVAILABLE"
    OFF = "OFF"
    ON = "ON"
    PLAYING = "PLAYING"
    PAUSED = "PAUSED"
    STOPPED = "STOPPED"
    BUFFERING = "BUFFERING"


class RepeatMode(StrEnum):
    """Repeat modes for BluOS playback."""

    OFF = "OFF"
    ALL = "ALL"
    ONE = "ONE"


_BLUOS_STATE_MAP: dict[str, States] = {
    "play": States.PLAYING,
    "stream": States.PLAYING,
    "pause": States.PAUSED,
    "stop": States.ON,
    "connecting": States.BUFFERING,
}

_REPEAT_API_MAP: dict[RepeatMode, str] = {
    RepeatMode.ALL: "0",
    RepeatMode.ONE: "1",
    RepeatMode.OFF: "2",
}

_REPEAT_FROM_API_MAP: dict[str, RepeatMode] = {code: mode for mode, code in _REPEAT_API_MAP.items()}

_REPEAT_NEXT_MAP: dict[RepeatMode, RepeatMode] = {
    RepeatMode.OFF: RepeatMode.ALL,
    RepeatMode.ALL: RepeatMode.ONE,
    RepeatMode.ONE: RepeatMode.OFF,
}


class BluOSPlayer:
    """Wrapper for pyblu Player with event emission and connection management."""

    def __init__(self, device: BluOSDevice, loop: asyncio.AbstractEventLoop):
        """
        Initialize BluOS player wrapper.

        Args:
            device: Device configuration
            loop: Event loop for async operations
        """
        self._device = device
        self._loop = loop
        self._player: Player | None = None
        self._events = AsyncIOEventEmitter()
        self._available = False
        self._connecting = False
        self._state = States.UNKNOWN
        self._reconnect_task: asyncio.Task | None = None
        self._reconnect_delay = MIN_RECONNECT_DELAY
        # Start of the current series of failed connect attempts (for the fast
        # network-unreachable retry window); None when connected/idle.
        self._connect_series_start: float | None = None
        self._last_etag: str | None = None
        self._inputs: list[Input] = []
        self._presets: list[Preset] = []
        self._repeat_mode = RepeatMode.OFF
        self._sleep_timer = 0
        self._current_preset_name: str | None = None
        # What was playing at the last poll, and until when a switch made by us
        # may still be on its way (see _track_current_preset).
        self._playing_source: tuple[str, str] | None = None
        self._source_switch_until: float | None = None
        # /Status fields pyblu does not parse (stream quality, service name).
        self._status_extras: dict[str, str] = {}

        # Latest multi-room sync status, refreshed opportunistically on each poll.
        # Used to render the group sensor and to resolve current followers/leader.
        self._sync_status: SyncStatus | None = None

        # Volume handling - worker queues for sequential processing
        self._volume_queue: asyncio.Queue[int | None] = asyncio.Queue()
        self._mute_queue: asyncio.Queue[bool | None] = asyncio.Queue()
        self._volume_worker_task: asyncio.Task | None = None
        self._mute_worker_task: asyncio.Task | None = None

        # Target state tracking - requested vs actual volume/mute state
        self._target_volume: int | None = None
        self._target_mute: bool | None = None

        # Volume debouncing - prevents UI jitter by ignoring duplicate updates
        self._last_volume_update: float | None = None  # timestamp of last volume update
        self._volume_debounce_ms: int = 100

        # Last known device state — avoids extra status() calls in commands
        self._last_known_volume: int | None = None
        self._last_known_mute: bool | None = None

        # Source list cache — invalidated when inputs/presets are reloaded
        self._source_list_cache: list[str] | None = None

        # Pending poll task — used to coalesce rapid _schedule_poll calls
        self._pending_poll_task: asyncio.Task | None = None

    @property
    def id(self) -> str:
        """Device ID."""
        return self._device.id

    @property
    def name(self) -> str:
        """Device name."""
        return self._device.name

    @property
    def device(self) -> BluOSDevice:
        """Device configuration."""
        return self._device

    @property
    def events(self) -> AsyncIOEventEmitter:
        """Event emitter for state changes."""
        return self._events

    @property
    def available(self) -> bool:
        """Whether the device is available."""
        return self._available

    @property
    def state(self) -> States:
        """Current player state."""
        return self._state

    @property
    def inputs(self) -> list[Input]:
        """Available inputs."""
        return self._inputs

    @property
    def presets(self) -> list[Preset]:
        """Available presets."""
        return self._presets

    @property
    def repeat_mode(self) -> RepeatMode:
        """Current repeat mode."""
        return self._repeat_mode

    @property
    def sleep_timer(self) -> int:
        """Current sleep timer in minutes (0 = off)."""
        return self._sleep_timer

    @property
    def current_preset_name(self) -> str | None:
        """Name of currently selected preset, or None if not playing a preset."""
        return self._current_preset_name

    @property
    def is_reconnecting(self) -> bool:
        """Whether a reconnect attempt is currently scheduled or in progress."""
        return self._reconnect_task is not None and not self._reconnect_task.done()

    async def ensure_connected(self, timeout: float = CONNECT_WAIT_FOR_COMMAND) -> bool:
        """
        Make sure the player is connected, waiting up to ``timeout`` seconds.

        Called by command handlers only (never by the background poller, so it
        cannot reopen connections after ENTER_STANDBY). Joins a connect that is
        already running, or starts one right away (skipping any pending backoff
        sleep) so commands arriving during the wake-up reconnect succeed instead
        of failing with 503.

        Returns:
            True if the player is available when done, False on timeout.
        """
        if self._available:
            return True
        deadline = self._loop.time() + timeout
        while True:
            if self._available:
                return True
            remaining = deadline - self._loop.time()
            if remaining <= 0:
                return False
            if self._connecting:
                await asyncio.sleep(min(NETWORK_RETRY_DELAY, remaining))
                continue
            # Nothing is connecting: skip the backoff sleep and connect now.
            if self._reconnect_task and not self._reconnect_task.done():
                self._reconnect_task.cancel()
                self._reconnect_task = None
            task = self._loop.create_task(self.connect())
            try:
                await asyncio.wait_for(asyncio.shield(task), remaining)
            except asyncio.TimeoutError:
                return self._available
            except Exception:  # connect() handles its own errors; be defensive
                pass
            if not self._available:
                await asyncio.sleep(min(NETWORK_RETRY_DELAY, max(deadline - self._loop.time(), 0)))

    @staticmethod
    def _is_network_unreachable(err: BaseException | None) -> bool:
        """True if the exception chain contains ENETUNREACH (network not up yet)."""
        seen = 0
        while err is not None and seen < 10:
            if isinstance(err, OSError) and err.errno == errno.ENETUNREACH:
                return True
            os_err = getattr(err, "os_error", None)
            if isinstance(os_err, OSError) and os_err.errno == errno.ENETUNREACH:
                return True
            err = err.__cause__ or err.__context__
            seen += 1
        return False

    def _is_available(self) -> bool:
        """Check if player is connected and available for commands."""
        return self._player is not None and self._available

    async def _raw_get(self, path: str, params: dict[str, str] | None = None, timeout: float = 10) -> str:
        """
        Send a GET request to {base_url}{path} and return the response body.

        This is the single point of contact with pyblu's private attributes
        (_session, base_url). If pyblu's internals change, only this method
        and _raw_get_play_url need updating.

        Raises:
            aiohttp.ClientError: On network or HTTP error.
        """
        url = f"{self._player.base_url}{path}"
        async with self._player._session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            resp.raise_for_status()
            return await resp.text()

    async def _raw_get_play_url(self, play_url: str, timeout: float = 10) -> None:
        """
        Resolve and GET a BluOS playURL (may be relative or absolute).

        The URL is treated as already-encoded to avoid yarl re-encoding
        percent-escaped characters in the query string.

        Raises:
            aiohttp.ClientError: On network or HTTP error.
        """
        if play_url.startswith(("http://", "https://")):
            full_url = play_url
        else:
            base = self._player.base_url
            full_url = f"{base}{play_url}" if play_url.startswith("/") else f"{base}/{play_url}"
        async with self._player._session.get(
            YarlURL(full_url, encoded=True), timeout=aiohttp.ClientTimeout(total=timeout)
        ) as resp:
            resp.raise_for_status()

    async def _fetch_status(
        self, player: Player, etag: str | None, poll_timeout: int, timeout: float
    ) -> tuple[Status, dict[str, str]]:
        """
        Long-poll /Status ourselves and return pyblu's ``Status`` plus the extras.

        Same request as ``pyblu.Player.status()`` (``etag`` + ``timeout`` query
        params; the player holds the request until the status changes or the
        poll timeout passes), but we keep the raw body so we can also read the
        fields pyblu drops (see ``parse_status_extras``). One request per poll,
        exactly as before. Parsing still goes through pyblu's ``parse_status``.

        Errors are mapped like pyblu's ``@_wrap_in_unreachable_error`` so the
        poll loop's reconnect handling is unchanged: timeouts and connection
        errors become ``PlayerUnreachableError``; other HTTP errors become
        ``PlayerError`` (pyblu would let those escape as raw aiohttp errors).
        """
        params: dict[str, str] = {}
        if etag is not None:
            if poll_timeout >= timeout:
                raise ValueError("poll_timeout has to be smaller than timeout")
            params = {"etag": etag, "timeout": str(poll_timeout)}
        try:
            async with player._session.get(  # pylint: disable=protected-access
                f"{player.base_url}/Status", params=params, timeout=aiohttp.ClientTimeout(total=timeout)
            ) as resp:
                resp.raise_for_status()
                body = await resp.read()
        except TimeoutError as e:
            raise PlayerUnreachableError(f"Timeout during request: {e}") from e
        except aiohttp.ClientConnectionError as e:
            raise PlayerUnreachableError(f"Connection error: {e}") from e
        except aiohttp.ClientError as e:
            raise PlayerError(f"Status request failed: {e}") from e
        return parse_status(body), parse_status_extras(body)

    async def _volume_worker(self) -> None:
        """Process volume commands from queue sequentially, collapsing rapid changes."""
        while True:
            volume = await self._volume_queue.get()
            if volume is None:  # Shutdown signal
                break
            # Drain any intermediate values queued while we were waiting — only
            # the most recent target matters for the device.
            while not self._volume_queue.empty():
                next_val = self._volume_queue.get_nowait()
                if next_val is None:  # Shutdown signal in drain
                    self._volume_queue.task_done()
                    volume = None
                    break
                self._volume_queue.task_done()
                volume = next_val
            if volume is None:
                break
            try:
                await self._player.volume(level=volume)
                await asyncio.sleep(0.1)  # Device processing delay
            except PlayerError as e:
                _LOG.error("Volume worker error: %s", e)
                self._target_volume = None
                self._last_volume_update = None
            finally:
                self._volume_queue.task_done()

    async def _mute_worker(self) -> None:
        """Process mute commands from queue sequentially."""
        while True:
            muted = await self._mute_queue.get()
            if muted is None:  # Shutdown signal
                break
            try:
                await self._player.volume(mute=muted)
                await asyncio.sleep(0.1)  # Device processing delay
            except PlayerError as e:
                _LOG.error("Mute worker error: %s", e)
                self._target_mute = None
            finally:
                self._mute_queue.task_done()

    async def connect(self) -> bool:
        """
        Connect to the BluOS player.

        Returns:
            True if connected successfully, False otherwise
        """
        if self._connecting:
            return False

        self._connecting = True
        if self._connect_series_start is None:
            self._connect_series_start = time.monotonic()
        self._events.emit(Events.CONNECTING)

        # Tear down any workers/session left over from a previous connection so
        # reconnects don't accumulate orphaned worker tasks and unclosed sessions
        # (the reconnect path never calls disconnect()).
        await self._teardown()

        try:
            self._player = Player(
                self._device.address,
                self._device.port,
                default_timeout=self._device.timeout,
            )

            # Validate connection
            await self._player.sync_status()

            # Load inputs and presets
            await self._load_sources()

            self._available = True
            self._reconnect_delay = MIN_RECONNECT_DELAY
            self._connect_series_start = None

            # Start volume/mute worker tasks
            self._volume_worker_task = asyncio.create_task(self._volume_worker())
            self._mute_worker_task = asyncio.create_task(self._mute_worker())

            _LOG.info("Connected to %s at %s, emitting CONNECTED event", self._device.name, self._device.address)
            self._events.emit(Events.CONNECTED)
            return True

        except PlayerUnreachableError as e:
            _LOG.warning("Cannot reach %s: %s", self._device.name, e)
            self._available = False
            self._state = States.UNAVAILABLE
            self._events.emit(Events.DISCONNECTED)
            # Network not up yet right after wake-up: retry fast inside the window.
            in_window = (
                self._connect_series_start is not None
                and time.monotonic() - self._connect_series_start < NETWORK_RETRY_WINDOW
            )
            if in_window and self._is_network_unreachable(e):
                self._schedule_reconnect(delay=NETWORK_RETRY_DELAY, backoff=False)
            else:
                self._schedule_reconnect()
            return False

        except PlayerError as e:
            _LOG.error("Error connecting to %s: %s", self._device.name, e)
            self._available = False
            self._events.emit(Events.DISCONNECTED)
            self._schedule_reconnect()
            return False

        except Exception as e:
            _LOG.error("Unexpected error connecting to %s: %s", self._device.name, e)
            self._available = False
            self._events.emit(Events.DISCONNECTED)
            self._schedule_reconnect()
            return False

        finally:
            # Always reset _connecting, even if the task was cancelled mid-connect.
            # Without this, cancel_reconnect() during an in-progress connect() leaves
            # _connecting=True permanently, blocking all future reconnect attempts.
            self._connecting = False

    async def disconnect(self) -> None:
        """Disconnect from the BluOS player."""
        if self._reconnect_task:
            self._reconnect_task.cancel()
            self._reconnect_task = None

        await self._teardown()

        self._connect_series_start = None
        self._available = False
        self._connecting = False
        self._state = States.UNAVAILABLE
        self._events.emit(Events.DISCONNECTED)
        _LOG.info("Disconnected from %s", self._device.name)

    async def _teardown(self) -> None:
        """
        Cancel the volume/mute workers and close the player session.

        Idempotent and event-free, so it runs both from disconnect() and at the
        start of connect() to guarantee a clean slate. Without the connect()-time
        call, the reconnect path (which never calls disconnect()) leaks a worker
        pair and an unclosed HTTP session on every reconnect.
        """
        if self._volume_worker_task:
            await self._volume_queue.put(None)  # Shutdown signal
            try:
                await self._volume_worker_task
            except Exception:
                pass
            self._volume_worker_task = None
        if self._mute_worker_task:
            await self._mute_queue.put(None)  # Shutdown signal
            try:
                await self._mute_worker_task
            except Exception:
                pass
            self._mute_worker_task = None

        if self._player:
            try:
                await self._player.close()
            except Exception as e:
                _LOG.debug("Error closing player connection: %s", e)
            self._player = None

    def _schedule_reconnect(self, delay: float | None = None, backoff: bool = True) -> None:
        """
        Schedule a reconnection attempt.

        By default uses exponential backoff. ``delay``/``backoff=False`` schedule
        a fast fixed-delay retry that leaves the backoff state untouched.
        """
        # A pending task blocks rescheduling, except the reconnect task itself:
        # connect() runs inside it and must be able to chain the next retry
        # (otherwise a failed reconnect attempt would never be retried).
        if (
            self._reconnect_task
            and not self._reconnect_task.done()
            and self._reconnect_task is not asyncio.current_task()
        ):
            return

        async def reconnect() -> None:
            wait = self._reconnect_delay if delay is None else delay
            _LOG.debug("Scheduling reconnect to %s in %.2f seconds", self._device.name, wait)
            await asyncio.sleep(wait)
            if backoff:
                self._reconnect_delay = min(self._reconnect_delay * BACKOFF_FACTOR, MAX_RECONNECT_DELAY)
            try:
                await self.connect()
            except Exception as e:
                # Catch-all to ensure reconnect keeps trying
                _LOG.error("Unexpected error during reconnect to %s: %s", self._device.name, e)
                self._schedule_reconnect()

        self._reconnect_task = self._loop.create_task(reconnect())

    def cancel_reconnect(self) -> None:
        """Cancel any pending reconnect task and reset the backoff delay."""
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            self._reconnect_task = None
        self._reconnect_delay = MIN_RECONNECT_DELAY

    async def _load_sources(self) -> None:
        """Load available inputs and presets."""
        if not self._player:
            return

        try:
            self._inputs = await self._player.inputs()
            _LOG.debug("Loaded %d inputs for %s", len(self._inputs), self._device.name)
        except PlayerError as e:
            _LOG.warning("Failed to load inputs: %s", e)
            self._inputs = []

        try:
            self._presets = await self._player.presets()
            _LOG.debug("Loaded %d presets for %s", len(self._presets), self._device.name)
        except PlayerError as e:
            # Keep the presets we already know: they become PRESET_* commands in
            # the entity options, and an emptied list would be sent to the
            # Remote and drop those commands there.
            _LOG.warning("Failed to load presets: %s", e)

        self._source_list_cache = None

    async def poll_status(self, use_etag: bool = True) -> dict[str, Any] | None:
        """
        Poll for status updates using long-polling.

        Args:
            use_etag: Whether to use etag for long-polling

        Returns:
            Dictionary of current attributes or None if unavailable
        """
        if not self._is_available():
            return None
        # Capture a local reference before the first await so that a concurrent
        # disconnect() / _teardown() setting self._player = None cannot cause an
        # AttributeError on the awaits below.
        player = self._player

        try:
            etag = self._last_etag if use_etag else None
            # Use a shorter timeout when actively playing/paused so state changes
            # (track change, pause) are reflected sooner. Fall back to the longer
            # standby_timeout when the player is idle/stopped.
            active_states = {States.PLAYING, States.PAUSED, States.BUFFERING}
            poll_timeout = (
                self._device.active_poll_timeout if self._state in active_states else self._device.standby_timeout
            )
            status, self._status_extras = await self._fetch_status(
                player, etag, poll_timeout=poll_timeout, timeout=poll_timeout + 5
            )
            self._last_etag = status.etag

            # Opportunistically refresh group membership alongside the status poll
            # (cheap, no long-poll). A failure here must not abort the status
            # update, so we keep the previous sync status on error.
            await self._refresh_sync_status()

            attributes = self._status_to_attributes(status)
            new_state = attributes["state"]

            if new_state != self._state:
                self._state = new_state
                _LOG.debug("%s state changed to %s", self._device.name, new_state)

            self._events.emit(Events.UPDATE, self.id, attributes)
            return attributes

        except PlayerUnreachableError as e:
            _LOG.warning("Lost connection to %s: %s", self._device.name, e)
            self._available = False
            self._state = States.UNAVAILABLE
            self._events.emit(Events.DISCONNECTED)
            self._schedule_reconnect()
            return None

        except PlayerError as e:
            _LOG.error("Error polling %s: %s", self._device.name, e)
            return None

    def get_absolute_image_url(self, image: str | None) -> str:
        """Convert relative image URL to absolute URL."""
        if not image:
            return ""
        if image.startswith(("http://", "https://")):
            return image
        base = f"http://{self._device.address}:{self._device.port}"
        return f"{base}{image}" if image.startswith("/") else f"{base}/{image}"

    def _status_to_attributes(self, status: Status) -> dict[str, Any]:
        """Convert pyblu Status to UC attributes."""
        image_url = self.get_absolute_image_url(status.image)
        # Update sleep timer from status
        self._sleep_timer = status.sleep or 0

        # Resolve a usable 0-100 level. BluOS reports volume == -1 for a player
        # that is part of a group (or has fixed output); the real level then
        # lives in group_volume. Caching -1 would make relative volume_up/down
        # step from -1 and collapse to 0 (see issue #3).
        effective_volume = status.volume
        if effective_volume is None or effective_volume < 0:
            effective_volume = status.group_volume

        # Cache raw device values so commands can use them without an extra status() call
        if effective_volume is not None and effective_volume >= 0:
            self._last_known_volume = effective_volume
        if status.mute is not None:
            self._last_known_mute = status.mute

        # Volume debouncing - use target if recently set to prevent UI jitter
        volume = effective_volume if effective_volume is not None and effective_volume >= 0 else self._last_known_volume
        if self._target_volume is not None:
            if self._last_volume_update is not None:
                if (time.time() - self._last_volume_update) * 1000 < self._volume_debounce_ms:
                    volume = self._target_volume
            # Clear target if device caught up
            if effective_volume == self._target_volume:
                self._target_volume = None
                self._last_volume_update = None

        # Mute state tracking - use target if set
        muted = status.mute
        if self._target_mute is not None:
            muted = self._target_mute
            # Clear target if device caught up
            if status.mute == self._target_mute:
                self._target_mute = None

        state = self._map_state(status.state)
        self._track_current_preset(status.input_id, state)
        extras = self._status_extras
        # Follow the player, so changes from the BluOS app show up and the mode
        # survives a restart. Keep the last known mode if it is not reported.
        self._repeat_mode = _REPEAT_FROM_API_MAP.get(extras.get("repeat", ""), self._repeat_mode)
        input_name = self._input_name(status.input_id)
        stream_quality = ""
        if state in (States.PLAYING, States.PAUSED, States.BUFFERING):
            # A stopped player keeps reporting the last track's quality.
            stream_quality = format_stream_quality(extras.get("stream_format", ""), extras.get("quality", ""))

        return {
            "state": state,
            "volume": volume,
            "volume_db": status.volume_db,
            "sleep_timer": self._sleep_timer,
            "input_name": input_name,
            "service_name": input_name or extras.get("service_name") or status.service or "",
            "stream_quality": stream_quality,
            "muted": muted,
            "media_title": status.name or "",
            "media_artist": status.artist or "",
            "media_album": status.album or "",
            "media_image_url": image_url,
            "media_duration": status.total_seconds or 0,
            "media_position": status.seconds or 0,
            "shuffle": status.shuffle or False,
            "repeat": self._repeat_mode,
            "source": status.input_id or "",
            "current_preset": self._current_preset_name,
            **self._group_info(status),
        }

    def _set_current_preset(self, name: str | None) -> None:
        """Record the preset (or None for an input) we just told the player to play."""
        self._current_preset_name = name
        self._source_switch_until = time.monotonic() + SOURCE_SWITCH_GRACE

    def _track_current_preset(self, input_id: str | None, state: States) -> None:
        """
        Keep the current preset in line with what the player is really playing.

        Radio and inputs are recognised by url, so a preset started in the BluOS
        app is found too. A preset that loads a play queue (playlist, mix) cannot
        be recognised; it stays current until the player moves to another source
        or queue.
        """
        if self._current_preset_name and not any(p.name == self._current_preset_name for p in self._presets):
            self._current_preset_name = None  # the preset was deleted

        if state not in (States.PLAYING, States.PAUSED):
            return
        stream_url = self._status_extras.get("stream_url", "")
        queue_id = self._status_extras.get("queue_id", "")
        if input_id:
            source = ("input", input_id)
            url = next((inp.url for inp in self._inputs if inp.id == input_id), stream_url)
        elif stream_url:
            source, url = ("stream", stream_url), stream_url
        elif queue_id:
            source, url = ("queue", queue_id), ""
        else:
            return

        matching = [p.name for p in self._presets if url and p.url == url]
        if self._source_switch_until is not None:
            if source == self._playing_source and time.monotonic() < self._source_switch_until:
                return  # still the old source
            self._source_switch_until = None
            if matching and self._current_preset_name not in matching:
                self._current_preset_name = matching[0]
        elif source != self._playing_source:
            self._current_preset_name = matching[0] if matching else None
        self._playing_source = source

    def _input_name(self, input_id: str | None) -> str:
        """Display name of the active physical input, or "" when streaming."""
        if not input_id:
            return ""
        for inp in self._inputs:
            if inp.id == input_id:
                return inp.text or input_id
        return ""

    def _group_info(self, status: Status) -> dict[str, Any]:
        """
        Derive multi-room group attributes from the cached sync status.

        Returns raw (ip, port) endpoints rather than names; mapping endpoints to
        friendly device names needs knowledge of the other configured players,
        which lives in the driver/entity layer.

        Keys:
            group_role: "leader", "follower" or "standalone"
            group_leader: (ip, port) of the leader if this player is a follower
            group_followers: list of (ip, port) followers if this player is leader
            group_name: BluOS group name (leader only), or ""
        """
        sync = self._sync_status
        if sync is not None and sync.leader is not None:
            role = "follower"
        elif sync is not None and sync.followers:
            role = "leader"
        else:
            role = "standalone"

        leader = (sync.leader.ip, sync.leader.port) if sync and sync.leader else None
        followers = [(f.ip, f.port) for f in sync.followers] if sync and sync.followers else []

        return {
            "group_role": role,
            "group_leader": leader,
            "group_followers": followers,
            "group_name": status.group_name or "",
        }

    async def _refresh_sync_status(self) -> None:
        """Refresh the cached sync status, leaving the previous value on error."""
        player = self._player
        if player is None:
            return
        try:
            self._sync_status = await player.sync_status()
        except (PlayerError, aiohttp.ClientError) as e:
            # pyblu lets HTTP status errors escape as raw aiohttp errors.
            _LOG.debug("Sync status refresh failed for %s: %s", self._device.name, e)

    @staticmethod
    def _map_state(bluos_state: str | None) -> States:
        """Map BluOS state to UC state."""
        if not bluos_state:
            return States.UNKNOWN
        return _BLUOS_STATE_MAP.get(bluos_state.lower(), States.ON)

    # Playback control methods

    def _schedule_poll(self) -> None:
        """Schedule a debounced status poll; cancels any pending poll from rapid commands."""
        if self._pending_poll_task and not self._pending_poll_task.done():
            self._pending_poll_task.cancel()
        self._pending_poll_task = asyncio.create_task(self._debounced_poll())
        self._pending_poll_task.add_done_callback(self._poll_task_done)

    async def _debounced_poll(self) -> None:
        await asyncio.sleep(0.15)
        await self.poll_status(use_etag=False)

    @staticmethod
    def _poll_task_done(task: asyncio.Task) -> None:
        """Log exceptions from fire-and-forget poll tasks."""
        if not task.cancelled() and task.exception():
            _LOG.debug("Scheduled poll task failed: %s", task.exception())

    async def play(self) -> bool:
        """Start playback."""
        if not self._is_available():
            return False
        try:
            await self._player.play()
            self._schedule_poll()
            return True
        except PlayerError as e:
            _LOG.error("Play failed: %s", e)
            return False

    async def pause(self) -> bool:
        """Pause playback."""
        if not self._is_available():
            return False
        try:
            await self._player.pause()
            self._schedule_poll()
            return True
        except PlayerError as e:
            _LOG.error("Pause failed: %s", e)
            return False

    async def stop(self) -> bool:
        """Stop playback."""
        if not self._is_available():
            return False
        try:
            await self._player.stop()
            self._schedule_poll()
            return True
        except PlayerError as e:
            _LOG.error("Stop failed: %s", e)
            return False

    async def next_track(self) -> bool:
        """Skip to next track."""
        if not self._is_available():
            return False
        try:
            await self._player.skip()
            self._schedule_poll()
            return True
        except PlayerError as e:
            _LOG.error("Skip failed: %s", e)
            return False

    async def previous_track(self) -> bool:
        """Go to previous track."""
        if not self._is_available():
            return False
        try:
            await self._player.back()
            self._schedule_poll()
            return True
        except PlayerError as e:
            _LOG.error("Back failed: %s", e)
            return False

    async def set_volume(self, level: int) -> bool:
        """
        Set volume level.

        Args:
            level: Volume level 0-100
        """
        if not self._is_available():
            return False
        level = max(0, min(100, level))
        self._target_volume = level
        self._last_volume_update = time.time()
        await self._volume_queue.put(level)
        self._schedule_poll()
        return True

    async def _adjust_volume(self, delta: int) -> bool:
        if not self._is_available():
            return False
        current = self._target_volume if self._target_volume is not None else (self._last_known_volume or 0)
        new_level = max(0, min(100, current + delta))
        self._target_volume = new_level
        self._last_volume_update = time.time()
        await self._volume_queue.put(new_level)
        self._schedule_poll()
        return True

    async def volume_up(self) -> bool:
        """Increase volume by configured step."""
        return await self._adjust_volume(self._device.volume_step)

    async def volume_down(self) -> bool:
        """Decrease volume by configured step."""
        return await self._adjust_volume(-self._device.volume_step)

    async def mute(self, muted: bool) -> bool:
        """
        Set mute state.

        Args:
            muted: True to mute, False to unmute
        """
        if not self._is_available():
            return False
        self._target_mute = muted
        await self._mute_queue.put(muted)
        self._schedule_poll()
        return True

    async def toggle_mute(self) -> bool:
        """Toggle mute state."""
        if not self._is_available():
            return False
        # Prefer pending target state; fall back to last known device state
        current_mute = self._target_mute if self._target_mute is not None else (self._last_known_mute or False)
        return await self.mute(not current_mute)

    async def set_shuffle(self, enabled: bool) -> bool:
        """
        Set shuffle mode.

        Args:
            enabled: True to enable shuffle
        """
        if not self._is_available():
            _LOG.warning("set_shuffle called but player not available")
            return False
        try:
            await self._player.shuffle(enabled)
            self._schedule_poll()
            return True
        except (PlayerError, aiohttp.ClientError) as e:
            _LOG.error("Set shuffle failed: %s", e)
            return False

    async def select_source(self, source_id: str) -> bool:
        """
        Select input source or preset.

        Args:
            source_id: Source identifier (input ID, preset name, or legacy 'preset:N')
        """
        if not self._is_available():
            return False

        try:
            # Legacy format: preset:N
            if source_id.startswith(PRESET_LEGACY_PREFIX):
                preset_id_str = source_id[len(PRESET_LEGACY_PREFIX) :]
                preset_id = int(preset_id_str)
                await self._player.load_preset(preset_id)
                # Find preset name for tracking
                for preset in self._presets:
                    if preset.id == preset_id:
                        self._set_current_preset(preset.name)
                        break
                self._schedule_poll()
                return True

            # Check if it's a preset name
            for preset in self._presets:
                if preset.name == source_id:
                    await self._player.load_preset(preset.id)
                    self._set_current_preset(preset.name)
                    self._schedule_poll()
                    return True

            # Find input by ID or name (not a preset)
            for inp in self._inputs:
                if inp.id == source_id or inp.text == source_id:
                    await self._player.play_url(inp.url)
                    self._set_current_preset(None)
                    self._schedule_poll()
                    return True

            _LOG.warning("Source not found: %s", source_id)
            return False

        except PlayerError as e:
            _LOG.error("Select source failed: %s", e)
            return False

    async def load_preset_by_command(self, command: str) -> bool:
        """
        Load preset by simple command ID.

        Args:
            command: Simple command ID (e.g., "PRESET_1")
        """
        if not self._is_available():
            return False

        if not command.startswith(PRESET_COMMAND_PREFIX):
            _LOG.warning("Invalid preset command: %s", command)
            return False

        try:
            preset_id = int(command[len(PRESET_COMMAND_PREFIX) :])
            await self._player.load_preset(preset_id)
            # Track preset name for select entity
            for preset in self._presets:
                if preset.id == preset_id:
                    self._set_current_preset(preset.name)
                    break
            self._schedule_poll()
            return True
        except (ValueError, PlayerError) as e:
            _LOG.error("Load preset by command failed: %s", e)
            return False

    def get_source_list(self) -> list[str]:
        """Get list of available sources (inputs + presets)."""
        if self._source_list_cache is None:
            self._source_list_cache = [inp.id or inp.text for inp in self._inputs] + [
                preset.name for preset in self._presets
            ]
        return self._source_list_cache

    def get_simple_commands(self) -> list[str]:
        """Get list of simple commands for presets and utilities."""
        commands = [f"{PRESET_COMMAND_PREFIX}{preset.id}" for preset in self._presets]
        commands.append("REFRESH_PRESETS")
        commands.append("SHUFFLE_TOGGLE")
        commands.append("REPEAT_TOGGLE")
        commands.append("SLEEP_TIMER")
        return commands

    async def refresh_presets(self) -> bool:
        """Refresh the list of available presets from the device."""
        if not self._is_available():
            return False

        try:
            self._presets = await self._player.presets()
            self._source_list_cache = None
            _LOG.info("Refreshed %d presets for %s", len(self._presets), self._device.name)
            self._events.emit(Events.PRESETS_CHANGED)
            return True
        except PlayerError as e:
            _LOG.error("Failed to refresh presets: %s", e)
            return False

    # Multi-room grouping methods

    async def get_sync_status(self) -> SyncStatus | None:
        """Get multi-room synchronization status."""
        if not self._is_available():
            return None
        try:
            return await self._player.sync_status()
        except PlayerError as e:
            _LOG.error("Get sync status failed: %s", e)
            return None

    async def add_follower(self, ip: str, port: int = 11000) -> bool:
        """
        Add a player to this group.

        Args:
            ip: IP address of the player to add
            port: Port of the player
        """
        if not self._is_available():
            return False
        try:
            await self._player.add_follower(ip, port)
            return True
        except PlayerError as e:
            _LOG.error("Add follower failed: %s", e)
            return False

    async def remove_follower(self, ip: str, port: int = 11000) -> bool:
        """
        Remove a player from this group.

        Args:
            ip: IP address of the player to remove
            port: Port of the player
        """
        if not self._is_available():
            return False
        try:
            await self._player.remove_follower(ip, port)
            return True
        except PlayerError as e:
            _LOG.error("Remove follower failed: %s", e)
            return False

    @property
    def sync_status(self) -> SyncStatus | None:
        """Most recently cached multi-room sync status (refreshed each poll)."""
        return self._sync_status

    async def group_with(self, target: "BluOSPlayer") -> bool:
        """Add ``target`` as a follower of this player (this player leads)."""
        ok = await self.add_follower(target.device.address, target.device.port)
        if ok:
            self._schedule_poll()
        return ok

    async def ungroup(self, target: "BluOSPlayer") -> bool:
        """Remove ``target`` from this player's group."""
        ok = await self.remove_follower(target.device.address, target.device.port)
        if ok:
            self._schedule_poll()
        return ok

    async def ungroup_all(self) -> bool:
        """Remove every follower so this player plays on its own again."""
        sync = await self.get_sync_status()
        if not sync or not sync.followers:
            return True  # already standalone
        ok = True
        for follower in sync.followers:
            ok = await self.remove_follower(follower.ip, follower.port) and ok
        self._schedule_poll()
        return ok

    async def leave_group(self, leader: "BluOSPlayer") -> bool:
        """Detach this player from its group by asking ``leader`` to drop it."""
        ok = await leader.remove_follower(self.device.address, self.device.port)
        if ok:
            self._schedule_poll()
            leader._schedule_poll()
        return ok

    async def is_grouped_with(self, target: "BluOSPlayer") -> bool:
        """Whether ``target`` is currently a follower of this player (fresh check)."""
        sync = await self.get_sync_status()
        if not sync or not sync.followers:
            return False
        return any(f.ip == target.device.address and f.port == target.device.port for f in sync.followers)

    async def set_repeat(self, mode: RepeatMode) -> bool:
        """
        Set repeat mode.

        Args:
            mode: Repeat mode (OFF, ALL, ONE)
        """
        if not self._is_available():
            return False
        try:
            await self._raw_get("/Repeat", params={"state": _REPEAT_API_MAP[mode]})
            self._repeat_mode = mode
            _LOG.debug("Repeat mode set to %s", mode)
            self._schedule_poll()
            return True
        except (PlayerError, aiohttp.ClientError) as e:
            _LOG.error("Set repeat failed: %s", e)
            return False

    async def toggle_repeat(self) -> bool:
        """Toggle repeat mode: OFF -> ALL -> ONE -> OFF."""
        return await self.set_repeat(_REPEAT_NEXT_MAP[self._repeat_mode])

    async def seek(self, position: int) -> bool:
        """
        Seek to a position in the current track.

        Args:
            position: Position in seconds
        """
        if not self._is_available():
            return False
        try:
            await self._player.play(seek=position)
            _LOG.debug("Seeked to position %d", position)
            self._schedule_poll()
            return True
        except (PlayerError, aiohttp.ClientError) as e:
            _LOG.error("Seek failed: %s", e)
            return False

    async def toggle_sleep_timer(self) -> int:
        """
        Toggle sleep timer through preset values.

        Returns:
            New sleep timer value in minutes (0 = off)
        """
        if not self._is_available():
            return 0
        try:
            # Use pyblu's sleep_timer which cycles: 15 -> 30 -> 45 -> 60 -> 90 -> 0
            new_value = await self._player.sleep_timer()
            self._sleep_timer = new_value
            _LOG.debug("Sleep timer set to %d minutes", new_value)
            self._schedule_poll()
            return new_value
        except PlayerError as e:
            _LOG.error("Toggle sleep timer failed: %s", e)
            return self._sleep_timer

    async def set_sleep_timer(self, minutes: int) -> bool:
        """
        Set the sleep timer to one of ``SLEEP_TIMER_STEPS`` (0 = off).

        BluOS only offers "next step" (/Sleep cycles 15→30→45→60→90→off), so we
        step until the player reports the requested value. That takes at most
        ``len(SLEEP_TIMER_STEPS)`` calls.
        """
        if minutes not in SLEEP_TIMER_STEPS:
            _LOG.warning("Unsupported sleep timer value: %s", minutes)
            return False
        if not self._is_available():
            return False
        player = self._player
        try:
            for _ in range(len(SLEEP_TIMER_STEPS)):
                if self._sleep_timer == minutes:
                    break
                self._sleep_timer = await player.sleep_timer()
        except PlayerError as e:
            _LOG.error("Set sleep timer failed: %s", e)
            return False
        self._schedule_poll()
        if self._sleep_timer != minutes:
            _LOG.warning("Sleep timer ended at %d instead of %d minutes", self._sleep_timer, minutes)
            return False
        return True

    async def select_input(self, name: str) -> bool:
        """Switch to a physical input by display name or id (never a preset)."""
        if not self._is_available():
            return False
        for inp in self._inputs:
            if name in (inp.text, inp.id):
                try:
                    await self._player.play_url(inp.url)
                except PlayerError as e:
                    _LOG.error("Select input failed: %s", e)
                    return False
                self._set_current_preset(None)
                self._schedule_poll()
                return True
        _LOG.warning("Input not found: %s", name)
        return False

    # Browse and search methods

    def _parse_browse_xml(self, xml_text: str) -> dict[str, Any]:
        """
        Parse BluOS /Browse XML response into a structured dict.

        Returns:
            Dict with keys: items, next_key, search_key, parent_key, service_name,
            service_icon, browse_type
        """
        root = ET.fromstring(xml_text)

        # Check for error response
        if root.tag == "error":
            message = root.findtext("message", "Unknown error")
            _LOG.warning("Browse error: %s", message)
            return {"items": [], "error": message}

        result: dict[str, Any] = {
            "items": [],
            "next_key": root.get("nextKey"),
            "search_key": root.get("searchKey"),
            "parent_key": root.get("parentKey"),
            "service_name": root.get("serviceName"),
            "service_icon": root.get("serviceIcon"),
            "browse_type": root.get("type", "menu"),
        }

        def parse_item(elem: ET.Element) -> dict[str, Any]:
            item: dict[str, Any] = {
                "text": elem.get("text", ""),
                "text2": elem.get("text2"),
                "image": elem.get("image"),
                "type": elem.get("type", "link"),
                "browse_key": elem.get("browseKey"),
                "play_url": elem.get("playURL"),
                "autoplay_url": elem.get("autoplayURL"),
                "context_menu_key": elem.get("contextMenuKey"),
                "action_url": elem.get("actionURL"),
                "input_type": elem.get("inputType"),
            }
            return item

        # Items can be directly under <browse> or inside <category> elements
        for category in root.findall("category"):
            cat_items = []
            for item_elem in category.findall("item"):
                cat_items.append(parse_item(item_elem))
            if cat_items:
                # Add category as a directory-like item containing sub-items
                result["items"].append(
                    {
                        "text": category.get("text", ""),
                        "type": "category",
                        "browse_key": None,
                        "play_url": None,
                        "autoplay_url": None,
                        "image": None,
                        "text2": None,
                        "context_menu_key": None,
                        "action_url": None,
                        "input_type": None,
                        "items": cat_items,
                    }
                )

        # Direct items under <browse>
        for item_elem in root.findall("item"):
            result["items"].append(parse_item(item_elem))

        return result

    async def browse(self, key: str | None = None) -> dict[str, Any]:
        """
        Browse music content on the BluOS player.

        Args:
            key: Browse key for navigation. None for top-level browse.

        Returns:
            Parsed browse results dict.
        """
        if not self._is_available():
            return {"items": [], "error": "Player not available"}

        try:
            # Build the URL with the browse key already percent-encoded so yarl doesn't
            # re-encode or normalise it. BluOS browse keys are themselves percent-encoded
            # strings; passing them through aiohttp params (which calls unquote first)
            # strips one encoding level and the player receives the wrong key.
            base = f"{self._player.base_url}/Browse"
            if key:
                yurl = YarlURL(f"{base}?key={quote(key, safe='')}", encoded=True)
            else:
                yurl = YarlURL(base, encoded=True)
            _LOG.debug("Browse request: /Browse key=%s", key)
            async with self._player._session.get(yurl, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                resp.raise_for_status()
                xml_text = await resp.text()
            _LOG.debug("Browse response length: %d", len(xml_text))
            return self._parse_browse_xml(xml_text)

        except (aiohttp.ClientError, ET.ParseError) as e:
            _LOG.error("Browse failed: %s", e)
            return {"items": [], "error": str(e)}

    async def search(self, search_key: str, query: str) -> dict[str, Any]:
        """
        Search music content on the BluOS player.

        Args:
            search_key: The searchKey from a previous browse response.
            query: Search text.

        Returns:
            Parsed search results dict.
        """
        if not self._is_available():
            return {"items": [], "error": "Player not available"}

        try:
            base = f"{self._player.base_url}/Browse"
            yurl = YarlURL(f"{base}?key={quote(search_key, safe='')}&q={quote(query, safe='')}", encoded=True)
            _LOG.debug("Search request: /Browse key=%s q=%s", search_key, query)
            async with self._player._session.get(yurl, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                resp.raise_for_status()
                xml_text = await resp.text()
            return self._parse_browse_xml(xml_text)

        except (aiohttp.ClientError, ET.ParseError) as e:
            _LOG.error("Search failed: %s", e)
            return {"items": [], "error": str(e)}

    async def play_browse_item(self, play_url: str) -> bool:
        """
        Play an item from browse results using its playURL.

        Args:
            play_url: The playURL or autoplayURL from a browse item.
        """
        if not self._is_available():
            return False

        try:
            # playURL is typically a relative URI like /Play?url=... with an already-encoded
            # query string. _raw_get_play_url handles both relative and absolute URLs and
            # prevents yarl from re-encoding percent-encoded characters.
            _LOG.debug("Playing browse item: %s", play_url)
            await self._raw_get_play_url(play_url)
            self._schedule_poll()
            return True
        except (aiohttp.ClientError, PlayerError) as e:
            _LOG.error("Play browse item failed: %s", e)
            return False

    async def clear_queue(self) -> bool:
        """Clear the play queue."""
        if not self._is_available():
            return False

        try:
            await self._raw_get("/Clear")
            self._schedule_poll()
            return True
        except (aiohttp.ClientError, PlayerError) as e:
            _LOG.error("Clear queue failed: %s", e)
            return False
