#!/usr/bin/env python3
"""BluOS integration driver for Unfolded Circle Remote."""

import asyncio
import logging
import os
import sys
from typing import Any

import aiohttp
import setup_flow
import ucapi
from bluos import BluOSPlayer
from bluos import Events as BluOSEvents
from config import BluOSDevice, Devices
from media_player import BluOSMediaPlayer
from pyblu.errors import PlayerError, PlayerUnreachableError
from remote_entity import BluOSRemote
from select_entity import BluOSInputSelect, BluOSPresetSelect, BluOSSleepTimerSelect
from sensor_entity import BluOSGroupSensor, BluOSSourceSensor, BluOSStreamQualitySensor, BluOSVolumeSensor

_LOG = logging.getLogger(__name__)

# Polling interval when no players are configured (in seconds)
NO_PLAYERS_POLL_INTERVAL = 5

# Event loop
_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(_LOOP)

# Integration API
api = ucapi.IntegrationAPI(_LOOP)

# Configured players and entities
_configured_players: dict[str, BluOSPlayer] = {}
_entities: dict[str, BluOSMediaPlayer] = {}
_select_entities: dict[str, BluOSPresetSelect] = {}
_sensor_entities: dict[str, BluOSGroupSensor] = {}
_remote_entities: dict[str, BluOSRemote] = {}
_devices: Devices | None = None

# Reverse maps for O(1) entity-id → device-id lookup in command handler and subscribe handler.
_entity_id_to_device_id: dict[str, str] = {}
_select_entity_id_to_device_id: dict[str, str] = {}
_sensor_entity_id_to_device_id: dict[str, str] = {}
_remote_entity_id_to_device_id: dict[str, str] = {}

# Status entities: selects and sensors that only mirror the player status. They
# share one lifecycle (update_attributes / set_unavailable /
# clear_cached_attributes), so they live in one registry instead of a dict each.
StatusEntity = (
    BluOSInputSelect | BluOSSleepTimerSelect | BluOSSourceSensor | BluOSVolumeSensor | BluOSStreamQualitySensor
)
_STATUS_ENTITY_TYPES = (
    BluOSInputSelect,
    BluOSSleepTimerSelect,
    BluOSSourceSensor,
    BluOSVolumeSensor,
    BluOSStreamQualitySensor,
)
_status_entities: dict[str, list[StatusEntity]] = {}
_status_entity_id_to_device_id: dict[str, str] = {}


def _push(entity: ucapi.Entity, changed: dict[str, Any]) -> None:
    """Send changed attributes to the Remote (no-op when nothing changed)."""
    if changed:
        api.configured_entities.update_attributes(entity.id, changed)


def _group_targets(device_id: str) -> list[BluOSPlayer]:
    """Return the other configured players ``device_id`` can be grouped with."""
    return [player for did, player in _configured_players.items() if did != device_id]


# Entities whose options changed while their player was not connected. The Remote
# is told about them once the player connects (see _refresh_options).
_pending_option_updates: set[str] = set()


def _refresh_options(device_id: str) -> None:
    """Rebuild a device's options (simple commands, remote UI) and tell the Remote.

    ``available_entities.update()`` makes ucapi send an ``entity_available``
    event, on which the Remote (firmware 2.14+) replaces the options of the
    configured entity. Older firmware is skipped by ucapi and picks the options
    up when it reads the available entities again.

    The event wakes the Remote, so it is only sent when the options really
    changed. The options *replace* those on the Remote, so while the player is
    not connected (presets may not be loaded yet) the event is held back until
    it is; otherwise the Remote would temporarily lose its PRESET_* commands.
    """
    player = _configured_players.get(device_id)
    # The remote entity borrows the media player's command list, so the media
    # player must be refreshed first.
    for entity in (_entities.get(device_id), _remote_entities.get(device_id)):
        if entity is None:
            continue
        previous = entity.options
        if entity.update_options() != previous:
            _pending_option_updates.add(entity.id)
        if entity.id in _pending_option_updates and player is not None and player.available:
            _pending_option_updates.discard(entity.id)
            _LOG.info("Options of %s changed, notifying the Remote", entity.id)
            api.available_entities.update(entity)


def _refresh_grouping_options() -> None:
    """Refresh the options of every media player and remote entity.

    The per-room ``GROUP_TOGGLE_*`` and ``GROUP_ALL`` commands are derived from
    the *other* configured players, so whenever the set of configured devices
    changes, every existing entity's options must be regenerated -- not just the
    one being added/removed. Without this, the first-configured device never
    gains grouping commands for devices added afterwards, because its options
    were built when it was the only player.
    """
    for device_id in _entities:
        _refresh_options(device_id)


# Remote state
_REMOTE_IN_STANDBY = False

# Event that is set while the remote is active and cleared during standby.
# The status poller waits on this instead of sleep-looping, so it consumes
# no CPU cycles while the remote is in standby.
_poller_active = asyncio.Event()

# One long-poll loop per player: device_id -> (player, task). Each player keeps
# its own long-poll open and re-arms it as soon as it returns, so a slow or idle
# player never holds up another. (A lock-step gather over all players left a
# player without an open long-poll until the slowest one returned — up to
# standby_timeout — so changes made in the BluOS app were picked up late or
# seemingly never.) Held so that _on_enter_standby() can cancel the loops,
# releasing their HTTP connections to the BluOS devices immediately.
_poll_loops: dict[str, tuple[BluOSPlayer, asyncio.Task]] = {}

# Wakes the status poller (supervisor) when the set of players that need a
# poll loop may have changed: a player connected, or a poll loop ended.
_poller_wakeup = asyncio.Event()

# Registry of all fire-and-forget background tasks. Keeps a strong reference so
# the event loop cannot GC them mid-flight. Tasks remove themselves on completion.
_background_tasks: set[asyncio.Task] = set()

# Last device state pushed to the remote. ucapi notifies the remote on every
# set_device_state() call even when the value is unchanged, and those messages
# can wake the remote from low-power mode, so we suppress redundant updates.
# Reset on each remote (re)connect so a fresh client always gets the state.
_last_device_state: ucapi.DeviceStates | None = None


def _create_task(coro) -> asyncio.Task:
    """Create a tracked background task so the GC cannot collect it mid-flight."""
    task = _LOOP.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


def _on_poller_done(task: asyncio.Task) -> None:
    """Log an unexpected status-poller exit — its death silently stops all polling."""
    _background_tasks.discard(task)
    if not task.cancelled() and (exc := task.exception()):
        _LOG.critical("Status poller died unexpectedly: %s", exc, exc_info=exc)


def _get_driver_path() -> str:
    """Get the path to driver.json, handling PyInstaller bundles."""
    _LOG.debug("sys.executable: %s", sys.executable)
    _LOG.debug("cwd: %s", os.getcwd())

    # Check multiple possible locations for driver.json
    candidates = [
        # Current working directory (UC Remote sets cwd to package root)
        "driver.json",
        # Relative to executable's parent (package_root/bin/driver -> package_root/driver.json)
        os.path.join(os.path.dirname(os.path.dirname(sys.executable)), "driver.json"),
        # Same directory as executable
        os.path.join(os.path.dirname(sys.executable), "driver.json"),
    ]

    for path in candidates:
        _LOG.debug("Checking for driver.json at: %s (exists: %s)", path, os.path.isfile(path))
        if os.path.isfile(path):
            _LOG.info("Found driver.json at: %s", path)
            return path

    _LOG.warning("driver.json not found in any expected location, using fallback")
    return "driver.json"


def _on_device_added(device: BluOSDevice) -> None:
    """Handle device added callback."""
    _LOG.info("Device added: %s", device.name)
    _create_task(_add_player(device))


def _on_device_removed(device_id: str) -> None:
    """Handle device removed callback."""
    _LOG.info("Device removed: %s", device_id)
    _create_task(_remove_player(device_id))


def _on_device_updated(device: BluOSDevice) -> None:
    """Handle changed settings of an existing device (e.g. from a restore)."""
    _LOG.info("Device updated: %s", device.name)
    _create_task(_restart_player(device))


def _device_entities(device_id: str) -> list[ucapi.Entity]:
    """All UC entities currently registered for a device."""
    stores = (_entities, _select_entities, _sensor_entities, _remote_entities)
    return [store[device_id] for store in stores if device_id in store] + list(_status_entities.get(device_id, []))


async def _add_player(device: BluOSDevice, keep_configured: frozenset[str] = frozenset()) -> None:
    """
    Add a BluOS player.

    Args:
        device: device configuration
        keep_configured: entity ids the Remote had subscribed before a restart.
            Their new entity objects are put into ``configured_entities``
            before connecting, so commands reach the new player and the
            initial state push after connect is delivered.
    """
    if device.id in _configured_players:
        _LOG.debug("Player already exists: %s", device.id)
        return

    player = BluOSPlayer(device, _LOOP)

    # Register event handlers
    player.events.on(BluOSEvents.CONNECTED, lambda: _on_player_connected(device.id))
    player.events.on(BluOSEvents.DISCONNECTED, lambda: _on_player_disconnected(device.id))
    player.events.on(BluOSEvents.UPDATE, _on_player_update)
    player.events.on(BluOSEvents.PRESETS_CHANGED, lambda: _refresh_options(device.id))

    _configured_players[device.id] = player

    # Create media player entity
    entity = BluOSMediaPlayer(device, player, lambda did=device.id: _group_targets(did))
    _entities[device.id] = entity
    _entity_id_to_device_id[entity.id] = device.id

    # Register entity with API
    if api.available_entities.contains(entity.id):
        api.available_entities.remove(entity.id)
    api.available_entities.add(entity)

    _LOG.info("Registered entity: %s", entity.id)

    # Create select entity for presets (options may be empty until player connects)
    select_entity = BluOSPresetSelect(device, player)
    _select_entities[device.id] = select_entity
    _select_entity_id_to_device_id[select_entity.id] = device.id

    # Register select entity with API
    if api.available_entities.contains(select_entity.id):
        api.available_entities.remove(select_entity.id)
    api.available_entities.add(select_entity)

    _LOG.info("Registered select entity: %s", select_entity.id)

    # Create group sensor entity (multi-room membership)
    sensor_entity = BluOSGroupSensor(device, player, lambda did=device.id: _group_targets(did))
    _sensor_entities[device.id] = sensor_entity
    _sensor_entity_id_to_device_id[sensor_entity.id] = device.id

    if api.available_entities.contains(sensor_entity.id):
        api.available_entities.remove(sensor_entity.id)
    api.available_entities.add(sensor_entity)

    _LOG.info("Registered group sensor entity: %s", sensor_entity.id)

    # Create remote entity (control surface delegating to the media player)
    remote_entity = BluOSRemote(device, player, entity)
    _remote_entities[device.id] = remote_entity
    _remote_entity_id_to_device_id[remote_entity.id] = device.id

    if api.available_entities.contains(remote_entity.id):
        api.available_entities.remove(remote_entity.id)
    api.available_entities.add(remote_entity)

    _LOG.info("Registered remote entity: %s", remote_entity.id)

    status_entities: list[StatusEntity] = [factory(device, player) for factory in _STATUS_ENTITY_TYPES]
    _status_entities[device.id] = status_entities
    for status_entity in status_entities:
        _status_entity_id_to_device_id[status_entity.id] = device.id
        if api.available_entities.contains(status_entity.id):
            api.available_entities.remove(status_entity.id)
        api.available_entities.add(status_entity)
    _LOG.info("Registered status entities: %s", [e.id for e in status_entities])

    for new_entity in (entity, select_entity, sensor_entity, remote_entity, *status_entities):
        if new_entity.id in keep_configured:
            api.configured_entities.remove(new_entity.id)
            api.configured_entities.add(new_entity)

    # The newly added device is now a grouping target for every previously
    # configured player, so regenerate all entities' simple commands.
    _refresh_grouping_options()

    # Connect if not in standby
    if not _REMOTE_IN_STANDBY:
        await player.connect()


async def _remove_player(device_id: str, restarting: bool = False) -> None:
    """
    Remove a BluOS player.

    Args:
        device_id: device to remove
        restarting: the player is added again right away, so leave the other
            players' grouping commands alone instead of having the Remote drop
            and re-add them.
    """
    # Snapshot entity objects by identity BEFORE the first await. If a
    # backup/restore adds the same device_id while we're awaiting disconnect(),
    # _add_player will register new entities; we must not delete those.
    player = _configured_players.pop(device_id, None)
    entity = _entities.get(device_id)
    select_entity = _select_entities.get(device_id)
    sensor_entity = _sensor_entities.get(device_id)
    remote_entity = _remote_entities.get(device_id)
    status_entities = _status_entities.get(device_id)

    loop_entry = _poll_loops.get(device_id)
    if loop_entry is not None and loop_entry[0] is player:
        del _poll_loops[device_id]
        loop_entry[1].cancel()

    if player:
        await player.disconnect()

    # Only remove each entity if it hasn't been replaced by a concurrent _add_player.
    if entity is not None and _entities.get(device_id) is entity:
        _entities.pop(device_id)
        _entity_id_to_device_id.pop(entity.id, None)
        _pending_option_updates.discard(entity.id)
        if api.available_entities.contains(entity.id):
            api.available_entities.remove(entity.id)
        if api.configured_entities.contains(entity.id):
            api.configured_entities.remove(entity.id)

    if select_entity is not None and _select_entities.get(device_id) is select_entity:
        _select_entities.pop(device_id)
        _select_entity_id_to_device_id.pop(select_entity.id, None)
        if api.available_entities.contains(select_entity.id):
            api.available_entities.remove(select_entity.id)
        if api.configured_entities.contains(select_entity.id):
            api.configured_entities.remove(select_entity.id)

    if sensor_entity is not None and _sensor_entities.get(device_id) is sensor_entity:
        _sensor_entities.pop(device_id)
        _sensor_entity_id_to_device_id.pop(sensor_entity.id, None)
        if api.available_entities.contains(sensor_entity.id):
            api.available_entities.remove(sensor_entity.id)
        if api.configured_entities.contains(sensor_entity.id):
            api.configured_entities.remove(sensor_entity.id)

    if remote_entity is not None and _remote_entities.get(device_id) is remote_entity:
        _remote_entities.pop(device_id)
        _remote_entity_id_to_device_id.pop(remote_entity.id, None)
        _pending_option_updates.discard(remote_entity.id)
        if api.available_entities.contains(remote_entity.id):
            api.available_entities.remove(remote_entity.id)
        if api.configured_entities.contains(remote_entity.id):
            api.configured_entities.remove(remote_entity.id)

    if status_entities is not None and _status_entities.get(device_id) is status_entities:
        _status_entities.pop(device_id)
        for status_entity in status_entities:
            _status_entity_id_to_device_id.pop(status_entity.id, None)
            if api.available_entities.contains(status_entity.id):
                api.available_entities.remove(status_entity.id)
            if api.configured_entities.contains(status_entity.id):
                api.configured_entities.remove(status_entity.id)

    if restarting:
        return

    # The removed device is no longer a grouping target for the remaining
    # players, so regenerate the surviving entities' simple commands.
    _refresh_grouping_options()


def _any_player_connected() -> bool:
    """Check if any player is currently connected."""
    return any(player.available for player in _configured_players.values())


async def _set_device_state(state: ucapi.DeviceStates) -> None:
    """Push device state to the remote, skipping the call if it is unchanged.

    ucapi notifies the remote on every set_device_state() call even when the
    value is the same; suppressing redundant pushes avoids waking the remote
    from low-power mode unnecessarily.
    """
    global _last_device_state
    if state == _last_device_state:
        return
    _last_device_state = state
    await api.set_device_state(state)


async def _update_device_state() -> None:
    """Update the integration device state based on player connections."""
    connected = _any_player_connected()
    new_state = ucapi.DeviceStates.CONNECTED if connected else ucapi.DeviceStates.DISCONNECTED
    _LOG.debug("Updating device state to %s (any player connected: %s)", new_state, connected)
    await _set_device_state(new_state)


def _on_player_connected(device_id: str) -> None:
    """Handle player connected event."""
    _LOG.info("Player connected: %s", device_id)
    if _LOG.isEnabledFor(logging.DEBUG):
        for pid, player in _configured_players.items():
            _LOG.debug("Player %s available: %s", pid, player.available)

    # Start this player's long-poll loop right away instead of waiting for the
    # supervisor's next wake-up.
    _poller_wakeup.set()

    if _REMOTE_IN_STANDBY:
        _LOG.debug("Remote in standby, skipping entity updates on player connect")
        return

    _create_task(_update_device_state())

    # Presets are loaded now: refresh the simple commands and the remote's UI
    _refresh_options(device_id)

    if device_id in _entities:
        # Trigger initial status poll
        _create_task(_poll_player(device_id))

    # Mark the remote on
    if device_id in _remote_entities:
        remote_entity = _remote_entities[device_id]
        changed = remote_entity.update_attributes({})
        if changed:
            api.configured_entities.update_attributes(remote_entity.id, changed)

    # Update select entity options now that presets are loaded
    if device_id in _select_entities:
        select_entity = _select_entities[device_id]
        player = _configured_players[device_id]
        _LOG.debug(
            "Refreshing select entity options for %s with %d presets: %s",
            device_id,
            len(player.presets),
            [p.name for p in player.presets],
        )
        changed = select_entity.refresh_options()
        if changed:
            _LOG.info(
                "Select entity %s options updated: %s",
                select_entity.id,
                select_entity.attributes.get("options", []),
            )
            # Update configured_entities to notify UC of the change
            if api.configured_entities.contains(select_entity.id):
                api.configured_entities.update_attributes(select_entity.id, changed)
            # Also update available_entities to ensure new subscriptions get correct data
            if api.available_entities.contains(select_entity.id):
                api.available_entities.update_attributes(select_entity.id, changed)


def _on_player_disconnected(device_id: str) -> None:
    """Handle player disconnected event."""
    _LOG.info("Player disconnected: %s", device_id)

    if _REMOTE_IN_STANDBY:
        _LOG.debug("Remote in standby, skipping entity updates on player disconnect")
        return

    _create_task(_update_device_state())

    if device_id in _entities:
        entity = _entities[device_id]
        changed = entity.set_unavailable()
        if changed:
            api.configured_entities.update_attributes(entity.id, changed)

    # Set select entity unavailable
    if device_id in _select_entities:
        select_entity = _select_entities[device_id]
        changed = select_entity.set_unavailable()
        if changed:
            api.configured_entities.update_attributes(select_entity.id, changed)

    # Set group sensor unavailable
    if device_id in _sensor_entities:
        sensor_entity = _sensor_entities[device_id]
        changed = sensor_entity.set_unavailable()
        if changed:
            api.configured_entities.update_attributes(sensor_entity.id, changed)

    # Set remote entity unavailable
    if device_id in _remote_entities:
        remote_entity = _remote_entities[device_id]
        changed = remote_entity.set_unavailable()
        if changed:
            api.configured_entities.update_attributes(remote_entity.id, changed)

    for status_entity in _status_entities.get(device_id, []):
        _push(status_entity, status_entity.set_unavailable())


def _on_player_update(device_id: str, attributes: dict[str, Any]) -> None:
    """Handle player update event."""
    if _REMOTE_IN_STANDBY:
        return

    if device_id in _entities:
        entity = _entities[device_id]
        changed = entity.update_attributes(attributes)
        if changed:
            api.configured_entities.update_attributes(entity.id, changed)

    # Update select entity attributes
    if device_id in _select_entities:
        select_entity = _select_entities[device_id]
        changed = select_entity.update_attributes(attributes)
        if changed:
            api.configured_entities.update_attributes(select_entity.id, changed)

    # Update group sensor attributes
    if device_id in _sensor_entities:
        sensor_entity = _sensor_entities[device_id]
        changed = sensor_entity.update_attributes(attributes)
        if changed:
            api.configured_entities.update_attributes(sensor_entity.id, changed)

    # Update remote entity state
    if device_id in _remote_entities:
        remote_entity = _remote_entities[device_id]
        changed = remote_entity.update_attributes(attributes)
        if changed:
            api.configured_entities.update_attributes(remote_entity.id, changed)

    for status_entity in _status_entities.get(device_id, []):
        _push(status_entity, status_entity.update_attributes(attributes))


async def _poll_player(device_id: str) -> None:
    """Poll a single player for status."""
    if device_id not in _configured_players:
        return

    player = _configured_players[device_id]
    await player.poll_status(use_etag=False)  # Initial poll without etag


async def _poll_single_player(device_id: str, player: BluOSPlayer) -> bool:
    """Long-poll a single player's status once. Returns True if the poll succeeded."""
    try:
        return await player.poll_status(use_etag=True) is not None
    except PlayerUnreachableError as e:
        _LOG.warning("Player %s unreachable: %s", device_id, e)
        return False
    except PlayerError as e:
        _LOG.error("Player error polling %s: %s", device_id, e)
        return False
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        _LOG.warning("Network error polling %s: %s", device_id, e)
        return False


def _poll_loop_wanted(device_id: str, player: BluOSPlayer) -> bool:
    """Whether ``player`` should currently have a long-poll loop running."""
    return _poller_active.is_set() and player.available and _configured_players.get(device_id) is player


async def _player_poll_loop(device_id: str, player: BluOSPlayer) -> None:
    """
    Keep one long-poll open on ``player`` until it is no longer wanted.

    Re-arms the long-poll as soon as the previous one returns. Stops when the
    player becomes unavailable (it schedules its own reconnect), is removed or
    replaced, or the Remote enters standby. A failed poll is followed by a short
    pause so a player answering every request with an error is not hammered.
    """
    try:
        while _poll_loop_wanted(device_id, player):
            if not await _poll_single_player(device_id, player) and _poll_loop_wanted(device_id, player):
                await asyncio.sleep(NO_PLAYERS_POLL_INTERVAL)
    finally:
        entry = _poll_loops.get(device_id)
        if entry is not None and entry[1] is asyncio.current_task():
            del _poll_loops[device_id]
        _poller_wakeup.set()


def _sync_poll_loops() -> None:
    """Start a poll loop for every available player without one; stop stale loops."""
    for device_id, (player, task) in list(_poll_loops.items()):
        if _configured_players.get(device_id) is not player:
            # Player removed or replaced (restart): drop the old object's loop.
            task.cancel()
            del _poll_loops[device_id]
    for device_id, player in list(_configured_players.items()):
        if device_id not in _poll_loops and _poll_loop_wanted(device_id, player):
            _poll_loops[device_id] = (player, _create_task(_player_poll_loop(device_id, player)))


def _cancel_poll_loops() -> None:
    """Cancel every player's poll loop (standby / shutdown)."""
    for _, task in _poll_loops.values():
        task.cancel()
    _poll_loops.clear()


async def _reconnect_player(device_id: str, player: BluOSPlayer) -> None:
    """Attempt to reconnect an unavailable player."""
    if not _poller_active.is_set():
        return  # Remote entered standby meanwhile: don't reopen connections.
    _LOG.debug("Player %s unavailable, attempting reconnect", device_id)
    try:
        connected = await player.connect()
        if connected:
            _LOG.info("Reconnected to player %s via poller", device_id)
    except PlayerUnreachableError as e:
        _LOG.debug("Player %s still unreachable: %s", device_id, e)
    except PlayerError as e:
        _LOG.debug("Reconnect attempt failed for %s: %s", device_id, e)
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        _LOG.debug("Network error reconnecting %s: %s", device_id, e)


async def _status_poller() -> None:
    """
    Supervise the per-player long-poll loops.

    Every available player gets its own loop (see ``_player_poll_loop``), so a
    change made outside the Remote (BluOS app, another controller, the next
    track starting) is picked up the moment the player answers its long-poll.
    This task only starts loops — woken via ``_poller_wakeup`` when a player
    connects or a loop ends — and retries players that are unavailable without
    a reconnect of their own. It sleeps on events, never on a fixed cadence,
    unless such a player is waiting to be retried.
    """
    while True:
        # Suspend completely during standby — no CPU wake-ups until the remote wakes up.
        await _poller_active.wait()
        _poller_wakeup.clear()

        _sync_poll_loops()

        # Players that are down and not already retrying on their own backoff
        # (e.g. added while the Remote was in standby).
        unavailable_players = [
            (device_id, player)
            for device_id, player in list(_configured_players.items())
            if not player.available and not player.is_reconnecting
        ]
        if unavailable_players:
            await asyncio.gather(
                *[_reconnect_player(device_id, player) for device_id, player in unavailable_players],
                return_exceptions=True,
            )
            _sync_poll_loops()

        if unavailable_players or not _configured_players:
            # Retry later, or sooner if a player connects / a loop ends.
            try:
                await asyncio.wait_for(_poller_wakeup.wait(), NO_PLAYERS_POLL_INTERVAL)
            except asyncio.TimeoutError:
                pass
        else:
            await _poller_wakeup.wait()


# UC API Event Handlers


async def _connect_unavailable_players() -> None:
    """Connect all players that are currently unavailable."""
    players_to_connect = [p for p in _configured_players.values() if not p.available]
    if players_to_connect:
        await _set_device_state(ucapi.DeviceStates.CONNECTING)
        await asyncio.gather(
            *[player.connect() for player in players_to_connect],
            return_exceptions=True,
        )


@api.listens_to(ucapi.Events.CONNECT)
async def _on_connect() -> None:
    """Handle UC Remote connect event."""
    global _last_device_state
    _LOG.info("UC Remote connected")
    # Force the next push so a freshly (re)connected remote always receives the
    # current device state, even if it matches the last value we sent.
    _last_device_state = None
    await _connect_unavailable_players()
    await _update_device_state()


@api.listens_to(ucapi.Events.DISCONNECT)
async def _on_disconnect() -> None:
    """Handle UC Remote disconnect event."""
    _LOG.info("UC Remote disconnected")


@api.listens_to(ucapi.Events.ENTER_STANDBY)
async def _on_enter_standby() -> None:
    """Handle UC Remote entering standby."""
    global _REMOTE_IN_STANDBY
    _LOG.info("UC Remote entering standby")
    _REMOTE_IN_STANDBY = True
    _poller_active.clear()  # Suspend the status poller completely during standby
    # Cancel every player's long-poll loop so their HTTP connections to the
    # BluOS devices are released before we tear the sessions down.
    _cancel_poll_loops()
    _poller_wakeup.set()  # Let the supervisor notice and park on _poller_active
    # Fully disconnect every player: closes the aiohttp session and stops the
    # volume/mute workers, matching the disconnect-on-standby convention used by
    # the other UC integrations. A connection held open across the remote's
    # suspend tends to come back stale and only fails after wake; tearing it down
    # now means we reconnect cleanly on EXIT_STANDBY. disconnect() also cancels
    # any pending reconnect backoff, so the explicit cancel_reconnect() loop is
    # no longer needed.
    await asyncio.gather(
        *[player.disconnect() for player in _configured_players.values()],
        return_exceptions=True,
    )
    await _set_device_state(ucapi.DeviceStates.DISCONNECTED)


@api.listens_to(ucapi.Events.EXIT_STANDBY)
async def _on_exit_standby() -> None:
    """Handle UC Remote exiting standby."""
    global _REMOTE_IN_STANDBY
    _LOG.info("UC Remote exiting standby")
    _REMOTE_IN_STANDBY = False
    _poller_active.set()  # Resume the status poller
    _poller_wakeup.set()
    await _connect_unavailable_players()
    await _update_device_state()

    # Force refresh status for all available players
    # Clear cached attributes so all current values are sent to the remote
    for device_id, entity in _entities.items():
        entity.clear_cached_attributes()
        if device_id in _select_entities:
            _select_entities[device_id].clear_cached_attributes()
        if device_id in _sensor_entities:
            _sensor_entities[device_id].clear_cached_attributes()
        if device_id in _remote_entities:
            _remote_entities[device_id].clear_cached_attributes()
        for status_entity in _status_entities.get(device_id, []):
            status_entity.clear_cached_attributes()

    # Parallel status refresh for all available players
    available_players = [(device_id, player) for device_id, player in _configured_players.items() if player.available]
    if available_players:
        _LOG.debug("Refreshing status for %d players after standby exit", len(available_players))
        await asyncio.gather(
            *[player.poll_status(use_etag=False) for _, player in available_players],
            return_exceptions=True,
        )


@api.listens_to(ucapi.Events.SUBSCRIBE_ENTITIES)
async def _on_subscribe_entities(entity_ids: list[str]) -> None:
    """Handle entity subscription."""
    _LOG.info("Subscribed to entities: %s", entity_ids)

    for entity_id in entity_ids:
        # O(1) lookup via reverse maps populated when entities are registered
        if device_id := _entity_id_to_device_id.get(entity_id):
            if device_id in _configured_players:
                player = _configured_players[device_id]
                # Clear cached state so the next poll pushes all attributes to the remote,
                # even if the entity was polled before this subscription (e.g. during setup).
                _entities[device_id].clear_cached_attributes()
                if not player.available:
                    await player.connect()
                else:
                    await player.poll_status(use_etag=False)
            continue

        if device_id := _select_entity_id_to_device_id.get(entity_id):
            select_entity = _select_entities[device_id]
            if device_id in _configured_players:
                player = _configured_players[device_id]
                if player.available and player.presets:
                    changed = select_entity.refresh_options()
                    if changed:
                        api.configured_entities.update_attributes(select_entity.id, changed)
                    else:
                        # Even if no change, send current attributes to ensure UC has them
                        api.configured_entities.update_attributes(select_entity.id, select_entity.attributes)
            continue

        if device_id := _sensor_entity_id_to_device_id.get(entity_id):
            sensor_entity = _sensor_entities[device_id]
            # Push current group state; the next poll refreshes it.
            sensor_entity.clear_cached_attributes()
            api.configured_entities.update_attributes(sensor_entity.id, sensor_entity.attributes)
            continue

        if device_id := _remote_entity_id_to_device_id.get(entity_id):
            remote_entity = _remote_entities[device_id]
            remote_entity.clear_cached_attributes()
            api.configured_entities.update_attributes(remote_entity.id, remote_entity.attributes)
            continue

        if device_id := _status_entity_id_to_device_id.get(entity_id):
            # Push the current values; the next poll refreshes them.
            for status_entity in _status_entities.get(device_id, []):
                if status_entity.id == entity_id:
                    status_entity.clear_cached_attributes()
                    api.configured_entities.update_attributes(status_entity.id, status_entity.attributes)


@api.listens_to(ucapi.Events.UNSUBSCRIBE_ENTITIES)
async def _on_unsubscribe_entities(entity_ids: list[str]) -> None:
    """Handle entity unsubscription."""
    _LOG.info("Unsubscribed from entities: %s", entity_ids)


# Setup Flow Handler


async def _restart_player(device: BluOSDevice) -> None:
    """
    Remove and re-add a player so updated config takes effect immediately.

    ucapi dispatches commands to the entity objects in ``configured_entities``
    (copied there on subscribe). Recreating the entities would otherwise leave
    the Remote's subscriptions without an entity until it resubscribes, so the
    subscribed ids are carried over to the new entity objects.
    """
    keep_configured = frozenset(
        e.id for e in _device_entities(device.id) if api.configured_entities.get(e.id) is not None
    )
    await _remove_player(device.id, restarting=True)
    await _add_player(device, keep_configured=keep_configured)


async def _setup_handler(msg: ucapi.SetupDriver) -> ucapi.SetupAction:
    """Handle setup driver messages."""
    result = await setup_flow.driver_setup_handler(msg)

    # Check if setup completed with device data
    if isinstance(result, ucapi.SetupComplete):
        device = setup_flow.get_configured_device()
        if device and _devices is not None:
            is_new = _devices.add_or_update(device, trigger_callbacks=False)

            # Fire player start/restart as a background task so SetupComplete is
            # returned to the Remote immediately — awaiting connect() here blocks
            # the response for up to connection-timeout seconds, which can cause
            # the UC Remote's setup wizard to time out and show an error.
            if is_new:
                _LOG.info("New device configured: %s (%s)", device.name, device.id)
                _create_task(_add_player(device))
            else:
                _LOG.info("Device reconfigured: %s (%s) — restarting player", device.name, device.id)
                _create_task(_restart_player(device))

    return result


def _configure_logging() -> None:
    """Configure logging based on environment."""
    log_level = os.getenv("UC_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, log_level, logging.INFO)

    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)-20s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Reduce noise from libraries
    logging.getLogger("zeroconf").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)


async def _main() -> None:
    """Main entry point."""
    global _devices

    _configure_logging()
    _LOG.info("Starting BluOS integration")
    _poller_active.set()  # Start in active state

    # Get configuration path
    config_home = os.getenv("UC_CONFIG_HOME", os.path.join(os.getcwd(), "data"))
    _LOG.info("Configuration path: %s", config_home)

    # Initialize device configuration
    _devices = Devices(
        config_home,
        add_handler=_on_device_added,
        remove_handler=_on_device_removed,
        update_handler=_on_device_updated,
    )
    _devices.load()
    setup_flow.set_devices(_devices)

    # Register existing devices
    existing_devices = _devices.all()
    if existing_devices:
        await _set_device_state(ucapi.DeviceStates.CONNECTING)
    for device in existing_devices:
        await _add_player(device)

    # Update device state after initial player setup
    await _update_device_state()

    # Start background status poller — done-callback logs unexpected exits
    poller_task = _create_task(_status_poller())
    poller_task.add_done_callback(_on_poller_done)

    # Run the integration API with setup handler
    await api.init(_get_driver_path(), _setup_handler)


if __name__ == "__main__":
    try:
        _LOOP.run_until_complete(_main())
        _LOOP.run_forever()
    except KeyboardInterrupt:
        _LOG.info("Shutting down...")
    finally:
        for player in _configured_players.values():
            _LOOP.run_until_complete(player.disconnect())
        _LOOP.close()
