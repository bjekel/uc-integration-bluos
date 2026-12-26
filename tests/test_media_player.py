"""Tests for media_player module."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import ucapi
from bluos import BluOSPlayer
from bluos import States as BluOSStates
from config import BluOSDevice
from media_player import BLUOS_FEATURES, BluOSMediaPlayer
from ucapi.media_player import Attributes, Commands, DeviceClasses, Features, States


class TestBluOSFeatures:
    """Tests for feature list."""

    def test_all_required_features(self):
        """Test all required features are present."""
        assert Features.ON_OFF in BLUOS_FEATURES
        assert Features.TOGGLE in BLUOS_FEATURES
        assert Features.VOLUME in BLUOS_FEATURES
        assert Features.VOLUME_UP_DOWN in BLUOS_FEATURES
        assert Features.MUTE_TOGGLE in BLUOS_FEATURES
        assert Features.PLAY_PAUSE in BLUOS_FEATURES
        assert Features.STOP in BLUOS_FEATURES
        assert Features.NEXT in BLUOS_FEATURES
        assert Features.PREVIOUS in BLUOS_FEATURES
        assert Features.FAST_FORWARD in BLUOS_FEATURES
        assert Features.REWIND in BLUOS_FEATURES
        assert Features.SHUFFLE in BLUOS_FEATURES
        assert Features.REPEAT in BLUOS_FEATURES
        assert Features.SEEK in BLUOS_FEATURES
        assert Features.SELECT_SOURCE in BLUOS_FEATURES
        assert Features.MEDIA_TITLE in BLUOS_FEATURES
        assert Features.MEDIA_ARTIST in BLUOS_FEATURES
        assert Features.MEDIA_ALBUM in BLUOS_FEATURES
        assert Features.MEDIA_IMAGE_URL in BLUOS_FEATURES
        assert Features.MEDIA_DURATION in BLUOS_FEATURES
        assert Features.MEDIA_POSITION in BLUOS_FEATURES


class TestBluOSMediaPlayer:
    """Tests for BluOSMediaPlayer entity."""

    @pytest.fixture
    def device(self):
        """Create a test device configuration."""
        return BluOSDevice(
            id="test_device",
            name="Test Player",
            address="192.168.1.100",
            port=11000,
        )

    @pytest.fixture
    def mock_player(self):
        """Create a mock BluOSPlayer."""
        player = MagicMock(spec=BluOSPlayer)
        player.id = "test_device"
        player.name = "Test Player"
        player.available = True
        player.state = BluOSStates.ON
        player.get_source_list.return_value = ["radio", "preset:1"]
        player.ensure_connected = AsyncMock(side_effect=lambda timeout=3.0: player.available)
        return player

    @pytest.fixture
    def entity(self, device, mock_player):
        """Create a BluOSMediaPlayer entity."""
        return BluOSMediaPlayer(device, mock_player)

    def test_initialization(self, entity):
        """Test entity initialization."""
        assert entity.id == "bluos_test_device"
        # ucapi wraps name in dict with language keys
        assert entity.name == {"en": "Test Player"}
        assert entity.device_class == DeviceClasses.SPEAKER
        assert entity.features == BLUOS_FEATURES

    def test_initial_attributes(self, entity):
        """Test initial attribute values."""
        assert entity.attributes[Attributes.STATE] == States.UNAVAILABLE
        assert entity.attributes[Attributes.VOLUME] == 0
        assert entity.attributes[Attributes.MUTED] is False
        assert entity.attributes[Attributes.MEDIA_TITLE] == ""
        assert entity.attributes[Attributes.SOURCE_LIST] == []

    def test_player_property(self, entity, mock_player):
        """Test player property."""
        assert entity.player == mock_player

    def test_map_state_playing(self, entity):
        """Test mapping PLAYING state."""
        result = entity._map_state(BluOSStates.PLAYING)
        assert result == States.PLAYING

    def test_map_state_paused(self, entity):
        """Test mapping PAUSED state."""
        result = entity._map_state(BluOSStates.PAUSED)
        assert result == States.PAUSED

    def test_map_state_on(self, entity):
        """Test mapping ON state."""
        result = entity._map_state(BluOSStates.ON)
        assert result == States.ON

    def test_map_state_unavailable(self, entity):
        """Test mapping UNAVAILABLE state."""
        result = entity._map_state(BluOSStates.UNAVAILABLE)
        assert result == States.UNAVAILABLE

    def test_map_state_unknown(self, entity):
        """Test mapping UNKNOWN state."""
        result = entity._map_state(BluOSStates.UNKNOWN)
        assert result == States.UNKNOWN

    def test_update_attributes(self, entity, mock_player):
        """Test updating attributes."""
        attributes = {
            "state": BluOSStates.PLAYING,
            "volume": 50,
            "muted": False,
            "media_title": "Test Song",
            "media_artist": "Test Artist",
            "media_album": "Test Album",
        }

        changed = entity.update_attributes(attributes)

        assert Attributes.STATE in changed
        assert changed[Attributes.STATE] == States.PLAYING
        assert Attributes.VOLUME in changed
        assert changed[Attributes.VOLUME] == 50
        assert Attributes.MEDIA_TITLE in changed
        assert changed[Attributes.MEDIA_TITLE] == "Test Song"

    def test_update_attributes_shuffle_state(self, entity, mock_player):
        """Test shuffle state is updated from attributes."""
        # Initially shuffle should be False (default)
        attributes = {"state": BluOSStates.PLAYING, "shuffle": True}
        changed = entity.update_attributes(attributes)

        assert Attributes.SHUFFLE in changed
        assert changed[Attributes.SHUFFLE] is True

        # Update to False
        attributes = {"state": BluOSStates.PLAYING, "shuffle": False}
        changed = entity.update_attributes(attributes)

        assert Attributes.SHUFFLE in changed
        assert changed[Attributes.SHUFFLE] is False

    def test_update_attributes_no_change(self, entity, mock_player):
        """Test updating attributes with same values returns empty."""
        attributes = {
            "state": BluOSStates.PLAYING,
            "volume": 50,
        }

        # First update
        entity.update_attributes(attributes)

        # Second update with same values
        changed = entity.update_attributes(attributes)

        assert Attributes.STATE not in changed
        assert Attributes.VOLUME not in changed

    def test_update_attributes_source_list(self, entity, mock_player):
        """Test source list is updated from player."""
        mock_player.get_source_list.return_value = ["input1", "preset:1", "preset:2"]

        attributes = {"state": BluOSStates.ON}
        changed = entity.update_attributes(attributes)

        assert Attributes.SOURCE_LIST in changed
        assert changed[Attributes.SOURCE_LIST] == ["input1", "preset:1", "preset:2"]

    def test_update_attributes_position_only_throttled(self, entity, mock_player):
        """A bare position advance during steady playback is not pushed.

        media_position ticks up every poll; pushing it each time wakes the
        Remote needlessly, so a position-only change is dropped from the diff.
        """
        # Baseline: title change carries position through.
        entity.update_attributes(
            {"state": BluOSStates.PLAYING, "media_title": "Song", "media_position": 30, "media_duration": 180}
        )

        # Next poll: only the position advanced.
        changed = entity.update_attributes(
            {"state": BluOSStates.PLAYING, "media_title": "Song", "media_position": 60, "media_duration": 180}
        )

        # Nothing is pushed, so the Remote stays asleep.
        assert changed == {}
        # ...but the entity still tracks the real position for seek math.
        assert entity.attributes[Attributes.MEDIA_POSITION] == 60

    def test_update_attributes_position_pushed_on_track_change(self, entity, mock_player):
        """A track change carries the (reset) position through to the Remote."""
        entity.update_attributes(
            {"state": BluOSStates.PLAYING, "media_title": "A", "media_position": 100, "media_duration": 180}
        )

        changed = entity.update_attributes(
            {"state": BluOSStates.PLAYING, "media_title": "B", "media_position": 0, "media_duration": 200}
        )

        assert changed[Attributes.MEDIA_TITLE] == "B"
        assert changed[Attributes.MEDIA_POSITION] == 0

    def test_update_attributes_position_pushed_on_state_change(self, entity, mock_player):
        """A play/pause transition repositions the bar, so position is pushed."""
        entity.update_attributes(
            {"state": BluOSStates.PLAYING, "media_title": "A", "media_position": 30, "media_duration": 180}
        )

        changed = entity.update_attributes(
            {"state": BluOSStates.PAUSED, "media_title": "A", "media_position": 45, "media_duration": 180}
        )

        assert changed[Attributes.STATE] == States.PAUSED
        assert changed[Attributes.MEDIA_POSITION] == 45

    @pytest.mark.asyncio
    async def test_update_attributes_position_pushed_after_skip(self, entity, mock_player):
        """An explicit skip invalidates the cached position, forcing a push."""
        mock_player.next_track = AsyncMock(return_value=True)
        entity.update_attributes(
            {"state": BluOSStates.PLAYING, "media_title": "A", "media_position": 100, "media_duration": 180}
        )

        # NEXT pops the cached position to force a refresh on the next poll.
        await entity.command(Commands.NEXT, {})

        # Same title/state, but the skip invalidated position -> push it anyway.
        changed = entity.update_attributes(
            {"state": BluOSStates.PLAYING, "media_title": "A", "media_position": 0, "media_duration": 180}
        )

        assert changed[Attributes.MEDIA_POSITION] == 0

    def test_position_push_carries_sample_timestamp(self, entity, mock_player):
        """Every pushed position is paired with an ISO-8601 UTC sample time."""
        before = datetime.now(tz=UTC)
        changed = entity.update_attributes(
            {"state": BluOSStates.PLAYING, "media_title": "A", "media_position": 30, "media_duration": 180}
        )
        after = datetime.now(tz=UTC)

        stamp = datetime.fromisoformat(changed[Attributes.MEDIA_POSITION_UPDATED_AT])
        assert stamp.tzinfo is not None
        assert before <= stamp <= after

    def test_throttled_position_updates_timestamp_locally_only(self, entity, mock_player):
        """A throttled position keeps position + timestamp consistent without pushing.

        ucapi answers entity-state requests from self.attributes, so the
        locally stored pair must not mix a fresh position with an old stamp.
        """
        first = entity.update_attributes(
            {"state": BluOSStates.PLAYING, "media_title": "A", "media_position": 30, "media_duration": 180}
        )
        first_stamp = first[Attributes.MEDIA_POSITION_UPDATED_AT]

        with patch("media_player.datetime") as mock_dt:
            mock_dt.now.return_value = datetime(2030, 1, 1, tzinfo=UTC)
            changed = entity.update_attributes(
                {"state": BluOSStates.PLAYING, "media_title": "A", "media_position": 60, "media_duration": 180}
            )

        assert changed == {}  # no wake
        assert entity.attributes[Attributes.MEDIA_POSITION] == 60
        assert entity.attributes[Attributes.MEDIA_POSITION_UPDATED_AT] == "2030-01-01T00:00:00+00:00"
        assert entity.attributes[Attributes.MEDIA_POSITION_UPDATED_AT] != first_stamp

    def test_position_pushed_when_same_title_restarts(self, entity, mock_player):
        """Repeat-one: same title and state, but the position jumped back."""
        base = {"state": BluOSStates.PLAYING, "media_title": "A", "media_duration": 180}
        entity.update_attributes({**base, "media_position": 170})

        changed = entity.update_attributes({**base, "media_position": 5})

        assert changed.keys() == {Attributes.MEDIA_POSITION, Attributes.MEDIA_POSITION_UPDATED_AT}
        assert changed[Attributes.MEDIA_POSITION] == 5
        # Once per restart: the next advance is throttled again.
        assert entity.update_attributes({**base, "media_position": 35}) == {}

    def test_position_jitter_is_not_pushed(self, entity, mock_player):
        """A position a moment behind the previous one must not wake the Remote."""
        base = {"state": BluOSStates.PLAYING, "media_title": "A", "media_duration": 180}
        entity.update_attributes({**base, "media_position": 30})

        assert entity.update_attributes({**base, "media_position": 28}) == {}

    def test_no_timestamp_without_position_push(self, entity, mock_player):
        """A non-position change (volume) never pushes the timestamp on its own."""
        entity.update_attributes({"state": BluOSStates.PLAYING, "media_title": "A", "media_position": 30, "volume": 10})
        changed = entity.update_attributes(
            {"state": BluOSStates.PLAYING, "media_title": "A", "media_position": 30, "volume": 20}
        )

        assert changed == {Attributes.VOLUME: 20}

    def test_set_unavailable(self, entity):
        """Test setting entity as unavailable."""
        # First set to playing
        entity.update_attributes({"state": BluOSStates.PLAYING})

        # Then set unavailable
        changed = entity.set_unavailable()

        assert Attributes.STATE in changed
        assert changed[Attributes.STATE] == States.UNAVAILABLE

    def test_set_unavailable_already_unavailable(self, entity):
        """Test set_unavailable when already unavailable returns empty."""
        # First call marks the entity UNAVAILABLE
        entity.set_unavailable()
        # Second call should return empty since already unavailable
        changed = entity.set_unavailable()
        assert changed == {}

    @pytest.mark.asyncio
    async def test_command_play_pause_when_playing(self, entity, mock_player):
        """Test play_pause command when playing."""
        entity.attributes[Attributes.STATE] = States.PLAYING
        mock_player.pause = AsyncMock(return_value=True)

        result = await entity.command(Commands.PLAY_PAUSE, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.pause.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_play_pause_when_paused(self, entity, mock_player):
        """Test play_pause command when paused."""
        entity.attributes[Attributes.STATE] = States.PAUSED
        mock_player.play = AsyncMock(return_value=True)

        result = await entity.command(Commands.PLAY_PAUSE, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.play.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_stop(self, entity, mock_player):
        """Test stop command."""
        mock_player.stop = AsyncMock(return_value=True)

        result = await entity.command(Commands.STOP, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_next(self, entity, mock_player):
        """Test next command."""
        mock_player.next_track = AsyncMock(return_value=True)

        result = await entity.command(Commands.NEXT, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.next_track.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_previous(self, entity, mock_player):
        """Test previous command."""
        mock_player.previous_track = AsyncMock(return_value=True)

        result = await entity.command(Commands.PREVIOUS, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.previous_track.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_volume(self, entity, mock_player):
        """Test volume command."""
        mock_player.set_volume = AsyncMock(return_value=True)

        result = await entity.command(Commands.VOLUME, {"volume": 75})

        assert result == ucapi.StatusCodes.OK
        mock_player.set_volume.assert_called_once_with(75)

    @pytest.mark.asyncio
    async def test_command_volume_up(self, entity, mock_player):
        """Test volume up command."""
        mock_player.volume_up = AsyncMock(return_value=True)

        result = await entity.command(Commands.VOLUME_UP, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.volume_up.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_volume_down(self, entity, mock_player):
        """Test volume down command."""
        mock_player.volume_down = AsyncMock(return_value=True)

        result = await entity.command(Commands.VOLUME_DOWN, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.volume_down.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_mute_toggle(self, entity, mock_player):
        """Test mute toggle command."""
        mock_player.toggle_mute = AsyncMock(return_value=True)

        result = await entity.command(Commands.MUTE_TOGGLE, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.toggle_mute.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_mute(self, entity, mock_player):
        """Test mute command."""
        mock_player.mute = AsyncMock(return_value=True)

        result = await entity.command(Commands.MUTE, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.mute.assert_called_once_with(True)

    @pytest.mark.asyncio
    async def test_command_unmute(self, entity, mock_player):
        """Test unmute command."""
        mock_player.mute = AsyncMock(return_value=True)

        result = await entity.command(Commands.UNMUTE, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.mute.assert_called_once_with(False)

    @pytest.mark.asyncio
    async def test_command_shuffle_set_mode(self, entity, mock_player):
        """Test shuffle command sets specific mode from param."""
        mock_player.set_shuffle = AsyncMock(return_value=True)

        # Set shuffle to True
        result = await entity.command(Commands.SHUFFLE, {"shuffle": True})
        assert result == ucapi.StatusCodes.OK
        mock_player.set_shuffle.assert_called_once_with(True)

        # Set shuffle to False
        mock_player.set_shuffle.reset_mock()
        result = await entity.command(Commands.SHUFFLE, {"shuffle": False})
        assert result == ucapi.StatusCodes.OK
        mock_player.set_shuffle.assert_called_once_with(False)

    @pytest.mark.asyncio
    async def test_command_shuffle_toggle(self, entity, mock_player):
        """Test SHUFFLE_TOGGLE simple command toggles shuffle state."""
        mock_player.set_shuffle = AsyncMock(return_value=True)

        # Initially shuffle is False, toggling should enable it
        result = await entity.command("SHUFFLE_TOGGLE", {})

        assert result == ucapi.StatusCodes.OK
        mock_player.set_shuffle.assert_called_once_with(True)

        # Now update the entity state to show shuffle is enabled
        mock_player.set_shuffle.reset_mock()
        entity.update_attributes({"state": "playing", "shuffle": True})

        # Toggling again should disable it
        result = await entity.command("SHUFFLE_TOGGLE", {})

        assert result == ucapi.StatusCodes.OK
        mock_player.set_shuffle.assert_called_once_with(False)

    @pytest.mark.asyncio
    async def test_command_repeat_set_mode(self, entity, mock_player):
        """Test repeat command sets specific mode from param."""
        from bluos import RepeatMode as BluOSRepeatMode

        mock_player.set_repeat = AsyncMock(return_value=True)

        # Set repeat to ALL
        result = await entity.command(Commands.REPEAT, {"repeat": "ALL"})
        assert result == ucapi.StatusCodes.OK
        mock_player.set_repeat.assert_called_once_with(BluOSRepeatMode.ALL)

        # Set repeat to ONE
        mock_player.set_repeat.reset_mock()
        result = await entity.command(Commands.REPEAT, {"repeat": "ONE"})
        assert result == ucapi.StatusCodes.OK
        mock_player.set_repeat.assert_called_once_with(BluOSRepeatMode.ONE)

        # Set repeat to OFF
        mock_player.set_repeat.reset_mock()
        result = await entity.command(Commands.REPEAT, {"repeat": "OFF"})
        assert result == ucapi.StatusCodes.OK
        mock_player.set_repeat.assert_called_once_with(BluOSRepeatMode.OFF)

    @pytest.mark.asyncio
    async def test_command_repeat_toggle(self, entity, mock_player):
        """Test REPEAT_TOGGLE simple command cycles through modes."""
        mock_player.toggle_repeat = AsyncMock(return_value=True)

        result = await entity.command("REPEAT_TOGGLE", {})

        assert result == ucapi.StatusCodes.OK
        mock_player.toggle_repeat.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_seek(self, entity, mock_player):
        """Test seek command."""
        mock_player.seek = AsyncMock(return_value=True)

        result = await entity.command(Commands.SEEK, {"media_position": 120})

        assert result == ucapi.StatusCodes.OK
        mock_player.seek.assert_called_once_with(120)

    @pytest.mark.asyncio
    async def test_command_fast_forward(self, entity, mock_player):
        """Test fast forward seeks forward by 10 seconds."""
        mock_player.seek = AsyncMock(return_value=True)
        # Set current position to 30 seconds
        entity.update_attributes({"state": "playing", "media_position": 30, "media_duration": 180})

        result = await entity.command(Commands.FAST_FORWARD, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.seek.assert_called_once_with(40)  # 30 + 10

    @pytest.mark.asyncio
    async def test_command_rewind(self, entity, mock_player):
        """Test rewind seeks backward by 10 seconds."""
        mock_player.seek = AsyncMock(return_value=True)
        # Set current position to 30 seconds
        entity.update_attributes({"state": "playing", "media_position": 30, "media_duration": 180})

        result = await entity.command(Commands.REWIND, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.seek.assert_called_once_with(20)  # 30 - 10

    @pytest.mark.asyncio
    async def test_command_rewind_at_start(self, entity, mock_player):
        """Test rewind at start doesn't go negative."""
        mock_player.seek = AsyncMock(return_value=True)
        # Set current position to 5 seconds (less than seek step)
        entity.update_attributes({"state": "playing", "media_position": 5, "media_duration": 180})

        result = await entity.command(Commands.REWIND, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.seek.assert_called_once_with(0)  # Can't go below 0

    @pytest.mark.asyncio
    async def test_command_sleep_timer(self, entity, mock_player):
        """Test sleep timer command."""
        mock_player.toggle_sleep_timer = AsyncMock(return_value=15)

        result = await entity.command("SLEEP_TIMER", {})

        assert result == ucapi.StatusCodes.OK
        mock_player.toggle_sleep_timer.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_select_source(self, entity, mock_player):
        """Test select source command."""
        mock_player.select_source = AsyncMock(return_value=True)

        result = await entity.command(Commands.SELECT_SOURCE, {"source": "radio"})

        assert result == ucapi.StatusCodes.OK
        mock_player.select_source.assert_called_once_with("radio")

    @pytest.mark.asyncio
    async def test_command_on(self, entity, mock_player):
        """Test on command (maps to play)."""
        mock_player.play = AsyncMock(return_value=True)

        result = await entity.command(Commands.ON, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.play.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_off(self, entity, mock_player):
        """Test off command (maps to stop)."""
        mock_player.stop = AsyncMock(return_value=True)

        result = await entity.command(Commands.OFF, {})

        assert result == ucapi.StatusCodes.OK
        mock_player.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_command_when_unavailable(self, entity, mock_player):
        """Test command returns error when player unavailable."""
        mock_player.available = False

        result = await entity.command(Commands.PLAY_PAUSE, {})

        assert result == ucapi.StatusCodes.SERVICE_UNAVAILABLE

    @pytest.mark.asyncio
    async def test_command_not_implemented(self, entity, mock_player):
        """Test unknown command returns NOT_IMPLEMENTED."""
        result = await entity.command("unknown_command", {})

        assert result == ucapi.StatusCodes.NOT_IMPLEMENTED

    @pytest.mark.asyncio
    async def test_command_failure(self, entity, mock_player):
        """Test command failure returns SERVER_ERROR."""
        mock_player.play = AsyncMock(return_value=False)

        result = await entity.command(Commands.ON, {})

        assert result == ucapi.StatusCodes.SERVER_ERROR
