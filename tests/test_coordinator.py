"""Tests for the GL.iNet Comet coordinator (slow HTTP tier + WS push) and entity base."""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import sys
from unittest.mock import Mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import aiohttp
import pytest

from custom_components.glinet_comet.api import (
    CometApiError,
    CometAuthError,
    CometConnectionError,
    CometRateLimitError,
)
from custom_components.glinet_comet.const import CONF_WS_RECONNECT_DELAY
from custom_components.glinet_comet.coordinator import CometDataUpdateCoordinator
from custom_components.glinet_comet.entity import CometAtxEntity, CometEntity
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

# --- Live-verified shapes (fw V1.9.1 release1, model RM1PE; see task-0-report.md) ---

ATX_RESULT = {
    "busy": False,
    "enabled": False,
    "leds": {"hdd": False, "power": False},
    "power": "off",
}
HID_RESULT = {
    "busy": False,
    "connected": True,
    "enabled": True,
    "jiggler": {"active": False, "enabled": True, "interval": 20, "schedule": []},
    "keyboard": {
        "leds": {"caps": False, "num": False, "scroll": False},
        "online": True,
        "outputs": {"active": "", "available": []},
    },
    "mouse": {
        "absolute": True,
        "online": True,
        "outputs": {"active": "usb", "available": ["usb", "usb_rel"]},
    },
    "online": True,
}
MSD_RESULT = {
    "available_devices": {},
    "busy": False,
    "drive": {"cdrom": True, "connected": False, "image": None, "rw": False},
    "drive_partition": {"cdrom": False, "connected": False, "image": None, "rw": True},
    "enabled": True,
    "online": False,
    "storage": {"downloading": None, "images": {}, "parts": {}, "uploading": None},
}
STREAMER_RESULT = {
    "features": {"h264": True, "h265": True},
    "limits": {},
    "params": {"desired_fps": 40, "h264_bitrate": 2000, "quality": 80},
    "streamer": {"source": {"online": True}},
}
GPIO_RESULT = {
    "model": {
        "scheme": {"inputs": {}, "outputs": {"out_1": {"switch": True}}},
        "view": {"header": {"title": [{"text": "GPIO", "type": "label"}]}, "table": []},
    },
    "state": {"inputs": {}, "outputs": {"out_1": {"online": True, "state": False}}},
}
SYSTEM_SECTION = {
    "kernel": {"machine": "aarch64", "release": "6.1.141"},
    "kvmd": {"version": "4.82"},
    "platform": {
        "base": "Rockchip RV1126B-P EVB V14 Board",
        "board": "rpi4",
        "model": "v3",
        "serial": "SN-LIVE-1",
        "type": "rpi",
        "video": "hdmi",
    },
}
HOSTNAME_RESULT = {"hostname": "comet-kvm", "success": True}
NETWORK_RESULT = {
    "config": {
        "dns_servers": ["10.0.0.1"],
        "gateway": "10.0.0.1",
        "interface": "eth0",
        "ip_address": "10.0.0.50",
        "is_dhcp": True,
        "mac_address": "AA:BB:CC:DD:EE:FF",
        "state": "online",
    },
    "success": True,
}
UPGRADE_VERSION_RESULT = {"model": "RM1PE", "version": "V1.9.1 release1"}
UPGRADE_COMPARE_RESULT = {
    "beta_version": "",
    "error": None,
    "local_model": "RM1PE",
    "local_version": "V1.9.1 release1",
    "server_model": "RM1PE",
    "server_version": "V1.9.1 release1",
}


SWITCH_RESULT = {
    "model": {"ports": [{"id": "1.1", "channel": 0, "name": ""}]},
    "summary": {"active_id": "1.1", "active_port": 0, "synced": True},
    "video": {"links": [True, False, False, False]},
    "usb_otg": {"links": [True, False, False, False]},
    "atx": {"busy": [], "leds": {"hdd": [], "power": []}},
}
HEALTH_RESULT = {"health": {"cpu": {"percent": 30}, "temp": {"cpu": 42.9}}}


class FakeClient:
    """Fake CometApiClient: records call counts, scriptable failures."""

    def __init__(self) -> None:
        self.calls: dict[str, int] = {}
        self._raise_always: dict[str, Exception] = {}
        self.ws_to_return: object | None = None
        self.ws_sequence: list = []

    def fail_always(self, name: str, exc: Exception) -> None:
        self._raise_always[name] = exc

    async def _call(self, name, result):
        self.calls[name] = self.calls.get(name, 0) + 1
        if name in self._raise_always:
            raise self._raise_always[name]
        return result

    async def get_atx(self):
        return await self._call("get_atx", copy.deepcopy(ATX_RESULT))

    async def get_info(self, fields):
        if fields == "system":
            return await self._call(
                "get_info_system", {"system": copy.deepcopy(SYSTEM_SECTION)}
            )
        if fields == "hw":
            return await self._call(
                "get_info_hw", {"hw": {"health": {}, "platform": {}}}
            )
        if fields == "health":
            return await self._call("get_info_health", copy.deepcopy(HEALTH_RESULT))
        raise AssertionError(f"unexpected fields={fields!r}")

    async def get_hid(self):
        return await self._call("get_hid", copy.deepcopy(HID_RESULT))

    async def get_msd(self):
        return await self._call("get_msd", copy.deepcopy(MSD_RESULT))

    async def get_streamer(self):
        return await self._call("get_streamer", copy.deepcopy(STREAMER_RESULT))

    async def get_gpio(self):
        return await self._call("get_gpio", copy.deepcopy(GPIO_RESULT))

    async def get_switch(self):
        return await self._call("get_switch", copy.deepcopy(SWITCH_RESULT))

    async def get_hostname(self):
        return await self._call("get_hostname", copy.deepcopy(HOSTNAME_RESULT))

    async def get_network_config(self):
        return await self._call("get_network_config", copy.deepcopy(NETWORK_RESULT))

    async def get_upgrade_version(self):
        return await self._call(
            "get_upgrade_version", copy.deepcopy(UPGRADE_VERSION_RESULT)
        )

    async def get_upgrade_compare(self):
        return await self._call(
            "get_upgrade_compare", copy.deepcopy(UPGRADE_COMPARE_RESULT)
        )

    async def connect_ws(self, stream: bool = True):
        ws = self.ws_sequence.pop(0) if self.ws_sequence else self.ws_to_return
        return await self._call("connect_ws", ws)


class FakeEntry:
    def __init__(self) -> None:
        self.entry_id = "test_entry"
        self.title = "Comet Test"
        self.data = {"host": "10.0.0.5"}
        self.options: dict = {}
        self.async_start_reauth_calls = 0

    def async_start_reauth(self, hass) -> None:
        self.async_start_reauth_calls += 1


class FakeHass:
    def __init__(self) -> None:
        self.tasks: list = []

    def async_create_background_task(self, coro, name):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


class FakeWSMsg:
    def __init__(self, type_, data=None) -> None:
        self.type = type_
        self._data = data

    def json(self):
        return self._data


class FakeWS:
    """Async-iterable fake aiohttp.ClientWebSocketResponse."""

    def __init__(self, messages: list[FakeWSMsg]) -> None:
        self._messages = list(messages)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._messages:
            raise StopAsyncIteration
        return self._messages.pop(0)

    async def close(self) -> None:
        self.closed = True


class FakeWSRaisingAfterOne:
    """Fake WS that yields one message, then raises mid-iteration (a drop)."""

    def __init__(self, message: FakeWSMsg, exc: Exception) -> None:
        self._message = message
        self._exc = exc
        self._yielded = False
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._yielded:
            self._yielded = True
            return self._message
        raise self._exc

    async def close(self) -> None:
        self.closed = True


def make_coordinator(client: FakeClient) -> CometDataUpdateCoordinator:
    return CometDataUpdateCoordinator(FakeHass(), FakeEntry(), client)


# --- (a) first update bootstraps all subsystems -----------------------------


@pytest.mark.asyncio
async def test_first_update_bootstraps_all_subsystems_and_returns_schema_keys():
    client = FakeClient()
    coord = make_coordinator(client)

    state = await coord._async_update_data()

    assert set(state) == {
        "atx",
        "hid",
        "msd",
        "streamer",
        "gpio",
        "gpio_model",
        "gpio_labels",
        "switch",
        "switch_model",
        "info",
        "glinet",
        "unsupported",
        "ws_connected",
    }
    assert state["atx"] == ATX_RESULT
    assert state["hid"]["connected"] is True
    assert state["msd"]["drive"]["cdrom"] is True
    assert state["streamer"]["params"]["desired_fps"] == 40
    assert state["info"]["system"]["platform"]["serial"] == "SN-LIVE-1"
    assert state["glinet"]["hostname"] == HOSTNAME_RESULT
    assert state["glinet"]["network"] == NETWORK_RESULT
    assert state["glinet"]["upgrade_version"] == UPGRADE_VERSION_RESULT
    assert state["glinet"]["upgrade_compare"] == UPGRADE_COMPARE_RESULT
    for key in ("get_atx", "get_info_system", "get_hid", "get_msd", "get_streamer", "get_gpio"):
        assert client.calls[key] == 1


@pytest.mark.asyncio
async def test_gpio_is_fetched_every_cycle():
    """gpio has no one-shot bootstrap any more -- it's polled every cycle,
    same as atx/hid/msd/streamer, so newly-appeared channels show up without
    a reload (see gpio.py's dynamic-add helper)."""
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()
    await coord._async_update_data()

    assert client.calls["get_gpio"] == 2
    # atx/info/hid/msd/streamer are polled every cycle -- hid/msd/streamer
    # get no WS-pushed writes back (MSD in particular pushes nothing), so
    # they can't rely on WS push alone and are re-polled every cycle too.
    assert client.calls["get_atx"] == 2
    # info_system is slow-gated (SLOW_READ_INTERVAL): read once, not per cycle.
    assert client.calls["get_info_system"] == 1
    assert client.calls["get_hid"] == 2
    assert client.calls["get_msd"] == 2
    assert client.calls["get_streamer"] == 2


@pytest.mark.asyncio
async def test_gpio_retried_after_first_cycle_failure():
    """A core failure on cycle 1 has no special effect on gpio.

    gpio is just another every-cycle optional read now (no bootstrap flag to
    spend or protect), so a core failure elsewhere in the same cycle (which
    discards the whole cycle's results) behaves exactly like it does for
    hid/msd/streamer: the next cycle just fetches it again.
    """
    client = FakeClient()
    client.fail_always("get_atx", CometConnectionError("down"))
    coord = make_coordinator(client)

    with pytest.raises(UpdateFailed):
        await coord._async_update_data()

    # All core/optional reads ran (gather is concurrent), but the cycle
    # raised before anything was committed to state.
    assert client.calls["get_hid"] == 1
    assert client.calls["get_gpio"] == 1
    assert coord._state["hid"] == {}

    client._raise_always.pop("get_atx")  # let the next cycle succeed

    state = await coord._async_update_data()

    assert client.calls["get_hid"] == 2
    assert client.calls["get_msd"] == 2
    assert client.calls["get_streamer"] == 2
    assert client.calls["get_gpio"] == 2
    assert state["hid"]["connected"] is True
    # A later-appearing gpio_model is applied once the read succeeds.
    assert state["gpio_model"]["outputs"] == GPIO_RESULT["model"]["scheme"]["outputs"]


@pytest.mark.asyncio
async def test_gpio_retried_every_cycle_after_transient_read_failure():
    """A retryable gpio-read failure (5xx) is retried next cycle, like any
    other optional read -- and unlike the old bootstrap-once design, a
    later success doesn't stop gpio from being fetched again afterwards.
    """
    client = FakeClient()
    client.fail_always("get_gpio", CometApiError("HTTP 500: boom", status=500))
    coord = make_coordinator(client)

    state = await coord._async_update_data()

    assert client.calls["get_gpio"] == 1
    assert state["gpio_model"] == {"inputs": {}, "outputs": {}}
    assert "gpio" not in state["unsupported"]
    assert state["hid"]["connected"] is True  # rest of the cycle still succeeded

    client._raise_always.pop("get_gpio")  # let the retry succeed

    state = await coord._async_update_data()

    assert client.calls["get_gpio"] == 2  # retried, not skipped
    assert state["gpio_model"]["outputs"] == GPIO_RESULT["model"]["scheme"]["outputs"]

    await coord._async_update_data()

    assert client.calls["get_gpio"] == 3  # fetched every cycle, even after success


def _gpio_records(caplog):
    return [r for r in caplog.records if r.name.endswith("coordinator") and "gpio" in r.getMessage()]


@pytest.mark.asyncio
async def test_gpio_first_transient_failure_warns(caplog):
    client = FakeClient()
    client.fail_always("get_gpio", CometApiError("HTTP 500: boom", status=500))
    coord = make_coordinator(client)

    with caplog.at_level(logging.DEBUG, logger="custom_components.glinet_comet.coordinator"):
        await coord._async_update_data()

    records = _gpio_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING


@pytest.mark.asyncio
async def test_gpio_second_consecutive_failure_is_debug_only(caplog):
    client = FakeClient()
    client.fail_always("get_gpio", CometApiError("HTTP 500: boom", status=500))
    coord = make_coordinator(client)

    await coord._async_update_data()  # first failure -- warns, consumed above
    caplog.clear()

    with caplog.at_level(logging.DEBUG, logger="custom_components.glinet_comet.coordinator"):
        await coord._async_update_data()  # second consecutive failure

    records = _gpio_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG


@pytest.mark.asyncio
async def test_gpio_warns_again_after_success_then_failure(caplog):
    client = FakeClient()
    client.fail_always("get_gpio", CometApiError("HTTP 500: boom", status=500))
    coord = make_coordinator(client)

    await coord._async_update_data()  # failure 1 -- warns, sets the flag

    client._raise_always.pop("get_gpio")
    await coord._async_update_data()  # success -- resets the warned flag

    client.fail_always("get_gpio", CometApiError("HTTP 500: boom again", status=500))
    caplog.clear()

    with caplog.at_level(logging.DEBUG, logger="custom_components.glinet_comet.coordinator"):
        await coord._async_update_data()  # failure 2 -- warns again

    records = _gpio_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING


@pytest.mark.asyncio
async def test_gpio_bootstrap_400_marks_unsupported_and_is_skipped_next_cycle():
    client = FakeClient()
    client.fail_always("get_gpio", CometApiError("ValidatorError: nope", status=400))
    coord = make_coordinator(client)

    state = await coord._async_update_data()

    assert "gpio" in state["unsupported"]
    assert client.calls["get_gpio"] == 1
    assert state["gpio_model"] == {"inputs": {}, "outputs": {}}

    await coord._async_update_data()

    assert client.calls["get_gpio"] == 1  # not called again
    assert state["msd"]["drive"]["cdrom"] is True


@pytest.mark.asyncio
async def test_gpio_result_fixture_not_aliased_across_coordinators():
    """FakeClient.get_gpio() must not share nested dicts with GPIO_RESULT.

    A shallow ``dict(GPIO_RESULT)`` copies only the top-level dict -- the
    nested ``model.scheme.outputs``/``state.outputs`` dicts stay the exact
    same objects, so ``_process_gpio_full`` (which stores those nested dicts
    directly into coordinator state) aliases coordinator state onto the
    module-level fixture. Mutating one coordinator's gpio state would then
    silently corrupt ``GPIO_RESULT`` for every other test that runs after it.
    """
    client = FakeClient()
    coord = make_coordinator(client)
    state = await coord._async_update_data()

    state["gpio_model"]["outputs"]["out_1"]["switch"] = False
    state["gpio"]["outputs"]["out_1"]["state"] = True

    assert GPIO_RESULT["model"]["scheme"]["outputs"]["out_1"]["switch"] is True
    assert GPIO_RESULT["state"]["outputs"]["out_1"]["state"] is False


# --- (b) optional read failure -> unsupported (400/404) vs retried (other) --


@pytest.mark.asyncio
async def test_optional_read_400_marks_unsupported_and_is_skipped_next_cycle():
    client = FakeClient()
    client.fail_always(
        "get_hostname", CometApiError("ValidatorError: nope", status=400)
    )
    coord = make_coordinator(client)

    state = await coord._async_update_data()

    assert "hostname" in state["unsupported"]
    assert "hostname" not in state["glinet"]
    assert client.calls["get_hostname"] == 1
    # core state intact despite the optional failure
    assert state["atx"] == ATX_RESULT
    assert state["hid"]["connected"] is True
    assert state["glinet"]["network"] == NETWORK_RESULT

    await coord._async_update_data()
    assert client.calls["get_hostname"] == 1  # not called again


@pytest.mark.asyncio
async def test_optional_read_404_marks_unsupported_and_is_skipped_next_cycle():
    client = FakeClient()
    client.fail_always("get_hostname", CometApiError("not found", status=404))
    coord = make_coordinator(client)

    state = await coord._async_update_data()

    assert "hostname" in state["unsupported"]
    assert client.calls["get_hostname"] == 1

    await coord._async_update_data()
    assert client.calls["get_hostname"] == 1  # not called again


@pytest.mark.asyncio
async def test_optional_read_transient_500_is_not_unsupported_and_retries():
    """A transient HTTP error must not permanently disable an optional read.

    Regression for: any CometApiError (500/503/ok:false) used to mark a
    field unsupported forever. Only status 400/404 (the firmware genuinely
    doesn't support the field) should do that -- anything else must be
    retried next cycle.
    """
    client = FakeClient()
    client.fail_always("get_hostname", CometApiError("HTTP 500: boom", status=500))
    coord = make_coordinator(client)

    state = await coord._async_update_data()

    assert "hostname" not in state["unsupported"]
    assert client.calls["get_hostname"] == 1

    client._raise_always.pop("get_hostname")
    state = await coord._async_update_data()

    assert client.calls["get_hostname"] == 2  # retried, not skipped
    assert state["glinet"]["hostname"] == HOSTNAME_RESULT
    assert "hostname" not in state["unsupported"]


# --- (c) core auth / rate-limit errors ---------------------------------------


@pytest.mark.asyncio
async def test_core_auth_error_raises_config_entry_auth_failed():
    client = FakeClient()
    client.fail_always("get_atx", CometAuthError("bad creds"))
    coord = make_coordinator(client)

    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_update_data()


@pytest.mark.asyncio
async def test_core_rate_limit_raises_update_failed_mentioning_seconds():
    client = FakeClient()
    client.fail_always("get_atx", CometRateLimitError(77))
    coord = make_coordinator(client)

    with pytest.raises(UpdateFailed) as exc_info:
        await coord._async_update_data()
    assert "77" in str(exc_info.value)


@pytest.mark.asyncio
async def test_core_connection_error_raises_update_failed():
    client = FakeClient()
    client.fail_always("get_info_system", CometConnectionError("timed out"))
    coord = make_coordinator(client)

    with pytest.raises(UpdateFailed):
        await coord._async_update_data()


# --- (c2) soft-core failure tier ----------------------------------------------
#
# A per-subsystem CometApiError on a core read (atx/info_system/hid/msd/
# streamer) no longer fails the whole cycle: the subsystem just keeps its
# last known state. Every test here runs one successful cycle first, since a
# core failure on the *first-ever* cycle is still strict (CometEntity.__init__
# snapshots device info from that first cycle).


def _key_records(caplog, key: str):
    return [
        r
        for r in caplog.records
        if r.name.endswith("coordinator") and key in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_core_read_500_keeps_cycle_successful():
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()  # good cycle first

    client.fail_always("get_msd", CometApiError("HTTP 500: boom", status=500))
    state = await coord._async_update_data()

    assert state["hid"]["connected"] is True
    assert state["msd"]["drive"]["cdrom"] is True  # last known state kept


@pytest.mark.asyncio
async def test_core_read_500_warns_once_then_debug(caplog):
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()  # good cycle first

    client.fail_always("get_msd", CometApiError("HTTP 500: boom", status=500))

    with caplog.at_level(logging.DEBUG, logger="custom_components.glinet_comet.coordinator"):
        await coord._async_update_data()  # cycle 2 -- first failure, warns
    records = _key_records(caplog, "msd")
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    caplog.clear()

    with caplog.at_level(logging.DEBUG, logger="custom_components.glinet_comet.coordinator"):
        await coord._async_update_data()  # cycle 3 -- second consecutive failure, debug only
    records = _key_records(caplog, "msd")
    assert len(records) == 1
    assert records[0].levelno == logging.DEBUG


@pytest.mark.asyncio
async def test_core_read_recovers_then_rewarns(caplog):
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()  # good cycle first

    client.fail_always("get_msd", CometApiError("HTTP 500: boom", status=500))
    await coord._async_update_data()  # cycle 2 -- fails, warns

    client._raise_always.pop("get_msd")
    applied: list[str] = []
    original_apply_read = coord._apply_read

    def spy_apply_read(key, result):
        applied.append(key)
        original_apply_read(key, result)

    coord._apply_read = spy_apply_read
    await coord._async_update_data()  # cycle 3 -- recovers, re-applied

    assert "msd" in applied

    caplog.clear()
    client.fail_always("get_msd", CometApiError("HTTP 500: boom again", status=500))
    with caplog.at_level(logging.DEBUG, logger="custom_components.glinet_comet.coordinator"):
        await coord._async_update_data()  # cycle 4 -- fails again, warns again

    records = _key_records(caplog, "msd")
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING


@pytest.mark.asyncio
async def test_core_read_500_not_marked_unsupported():
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()  # good cycle first

    client.fail_always("get_msd", CometApiError("HTTP 500: boom", status=500))
    state = await coord._async_update_data()

    assert "msd" not in state["unsupported"]
    assert client.calls["get_msd"] == 2

    state = await coord._async_update_data()

    assert "msd" not in state["unsupported"]
    assert client.calls["get_msd"] == 3  # retried every cycle, never skipped


@pytest.mark.asyncio
async def test_core_400_is_soft_not_unsupported():
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()  # good cycle first

    client.fail_always("get_atx", CometApiError("ValidatorError: nope", status=400))
    state = await coord._async_update_data()

    assert "atx" not in state["unsupported"]
    assert client.calls["get_atx"] == 2

    await coord._async_update_data()

    assert client.calls["get_atx"] == 3  # re-called next cycle, never skipped


@pytest.mark.asyncio
async def test_all_core_reads_failing_raises_update_failed():
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()  # good cycle first

    for name in ("get_atx", "get_info_system", "get_hid", "get_msd", "get_streamer"):
        client.fail_always(name, CometApiError("HTTP 500: boom", status=500))

    with pytest.raises(UpdateFailed):
        await coord._async_update_data()


@pytest.mark.asyncio
async def test_first_cycle_core_failure_raises_update_failed():
    client = FakeClient()
    client.fail_always("get_msd", CometApiError("HTTP 500: boom", status=500))
    coord = make_coordinator(client)

    with pytest.raises(UpdateFailed):
        await coord._async_update_data()


@pytest.mark.asyncio
async def test_first_cycle_gate_not_relaxed_by_silent_core_exceptions():
    """A plain (non-CometError) exception on every core read is neither a
    systemic failure nor a `CometApiError` core_failure, so it's silently
    skipped by the apply loop and the cycle returns normally -- but nothing
    actually landed in state. That must not count as "the first successful
    cycle": a later real core failure still needs to raise strictly, exactly
    as it would on an untouched fresh coordinator.
    """
    client = FakeClient()
    for name in ("get_atx", "get_info_system", "get_hid", "get_msd", "get_streamer"):
        client.fail_always(name, RuntimeError("boom"))
    coord = make_coordinator(client)

    await coord._async_update_data()  # returns normally (today's behavior)

    assert coord._had_successful_cycle is False

    client._raise_always.clear()
    client.fail_always("get_msd", CometApiError("HTTP 500: boom", status=500))

    with pytest.raises(UpdateFailed):
        await coord._async_update_data()  # still strict -- gate was never relaxed


@pytest.mark.asyncio
async def test_all_core_reads_failing_message_names_first_key():
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()  # good cycle first

    for name in ("get_atx", "get_info_system", "get_hid", "get_msd", "get_streamer"):
        client.fail_always(name, CometApiError("HTTP 500: boom", status=500))

    with pytest.raises(UpdateFailed) as exc_info:
        await coord._async_update_data()

    assert "all core reads failed; atx:" in str(exc_info.value)


@pytest.mark.asyncio
async def test_four_of_five_core_failures_is_soft():
    """4 of 5 core reads failing in the same cycle stays soft -- only 5-of-5
    ("nothing left to report") escalates to a hard failure.
    """
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()  # good cycle first

    for name in ("get_atx", "get_info_system", "get_hid", "get_msd"):
        client.fail_always(name, CometApiError("HTTP 500: boom", status=500))

    state = await coord._async_update_data()  # returns normally, no raise

    assert state["streamer"]["params"]["desired_fps"] == 40  # surviving subsystem applied


@pytest.mark.asyncio
async def test_soft_core_cycle_keeps_last_update_success():
    """A soft-core-failure cycle must not fail the whole update -- which the
    real HA `DataUpdateCoordinator` surfaces via `last_update_success`
    staying True.

    NOTE: the `_DUC` stub in tests/conftest.py sets `last_update_success =
    True` once in `__init__` and never updates it afterwards (it doesn't
    wrap `_async_update_data` with the try/except the real coordinator
    uses), so this attribute can't actually distinguish a soft success from
    a hard failure in this test harness -- the assertion below is a smoke
    check on the stub's fixed value, backed by the meaningful check that
    `_async_update_data` returns normally instead of raising.
    """
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()  # good cycle first

    client.fail_always("get_msd", CometApiError("HTTP 500: boom", status=500))
    state = await coord._async_update_data()  # returns normally, doesn't raise

    assert state is not None
    assert coord.last_update_success is True


@pytest.mark.asyncio
async def test_gpio_warn_reset_survives_a_raising_cycle(caplog):
    client = FakeClient()
    client.fail_always("get_gpio", CometApiError("HTTP 500: boom", status=500))
    coord = make_coordinator(client)

    with caplog.at_level(logging.DEBUG, logger="custom_components.glinet_comet.coordinator"):
        await coord._async_update_data()  # cycle 1 -- gpio fails, warns
    records = _gpio_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    caplog.clear()

    client._raise_always.pop("get_gpio")  # gpio recovers this cycle...
    client.fail_always("get_atx", CometConnectionError("down"))  # ...but this is systemic
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()  # cycle 2 -- raises; gpio's reset already happened

    client._raise_always.pop("get_atx")
    client.fail_always("get_gpio", CometApiError("HTTP 500: boom again", status=500))
    with caplog.at_level(logging.DEBUG, logger="custom_components.glinet_comet.coordinator"):
        await coord._async_update_data()  # cycle 3 -- gpio fails again, warns (not debug)
    records = _gpio_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING


# --- (d) WS message merge handlers -------------------------------------------


def test_partial_atx_frame_keeps_power():
    coord = make_coordinator(FakeClient())
    coord._state["atx"] = dict(ATX_RESULT)

    coord._process_ws_message({"event_type": "atx", "event": {"busy": True}})

    assert coord._state["atx"]["busy"] is True
    assert coord._state["atx"]["power"] == "off"  # untouched


def test_info_section_frames_merge_into_info():
    coord = make_coordinator(FakeClient())

    coord._process_ws_message({"event_type": "info", "event": {"auth": {"enabled": True}}})
    coord._process_ws_message(
        {"event_type": "info", "event": {"system": {"kernel": {"machine": "aarch64"}}}}
    )

    assert coord._state["info"]["auth"] == {"enabled": True}
    assert coord._state["info"]["system"]["kernel"]["machine"] == "aarch64"


def test_msd_frame_with_storage_replaces_it_wholesale():
    coord = make_coordinator(FakeClient())
    coord._state["msd"] = {"enabled": True, "storage": {"images": {"old.iso": {}}}}

    coord._process_ws_message({"event_type": "msd", "event": {"storage": {"images": {}}}})

    assert coord._state["msd"]["storage"] == {"images": {}}
    assert coord._state["msd"]["enabled"] is True  # untouched sibling key


def test_gpio_event_merges_channels_without_dropping_others():
    coord = make_coordinator(FakeClient())
    coord._state["gpio"] = {"inputs": {"ch0": {"state": False}}, "outputs": {}}

    coord._process_ws_message(
        {"event_type": "gpio", "event": {"state": {"inputs": {"ch1": {"state": True}}}}}
    )

    assert coord._state["gpio"]["inputs"]["ch0"] == {"state": False}
    assert coord._state["gpio"]["inputs"]["ch1"] == {"state": True}


def test_process_gpio_full_handles_non_dict_model():
    """A ``model`` that isn't a dict (e.g. a list) must not raise; treated as empty."""
    coord = make_coordinator(FakeClient())

    coord._process_gpio_full(
        {
            "model": [],
            "state": {"inputs": {"in_1": {"online": True, "state": True}}, "outputs": {}},
        }
    )

    assert coord._state["gpio_model"] == {"inputs": {}, "outputs": {}}
    assert coord._state["gpio"]["inputs"]["in_1"] == {"online": True, "state": True}
    assert coord._state["gpio_labels"] == {}


def test_process_gpio_full_handles_non_dict_view():
    """A ``model.view`` that isn't a dict (e.g. a string) must not raise labels."""
    coord = make_coordinator(FakeClient())

    coord._process_gpio_full(
        {
            "model": {
                "scheme": {"inputs": {}, "outputs": {"out_1": {"switch": True}}},
                "view": "x",
            },
            "state": {"inputs": {}, "outputs": {"out_1": {"online": True, "state": False}}},
        }
    )

    assert coord._state["gpio_model"]["outputs"] == {"out_1": {"switch": True}}
    assert coord._state["gpio"]["outputs"]["out_1"] == {"online": True, "state": False}
    assert coord._state["gpio_labels"] == {}


def test_process_gpio_full_handles_null_state_outputs():
    """A ``state.outputs`` of ``null`` must not raise; treated as empty, inputs still land."""
    coord = make_coordinator(FakeClient())

    coord._process_gpio_full(
        {
            "model": {
                "scheme": {"inputs": {"in_1": {}}, "outputs": {}},
                "view": {"table": []},
            },
            "state": {"inputs": {"in_1": {"online": True, "state": True}}, "outputs": None},
        }
    )

    assert coord._state["gpio"] == {
        "inputs": {"in_1": {"online": True, "state": True}},
        "outputs": {},
    }
    assert coord._state["gpio_model"]["inputs"] == {"in_1": {}}


def test_process_gpio_full_ignores_non_dict_event():
    """The HTTP path (_apply_read) can hand this a non-dict `result` on odd
    firmware -- must not raise, and must leave existing gpio state alone."""
    coord = make_coordinator(FakeClient())
    coord._state["gpio"] = {"inputs": {"in_1": {"online": True, "state": True}}, "outputs": {}}
    coord._state["gpio_model"] = {"inputs": {"in_1": {}}, "outputs": {}}
    coord._state["gpio_labels"] = {"in_1": "Door Sensor"}
    before_gpio = dict(coord._state["gpio"])
    before_model = dict(coord._state["gpio_model"])
    before_labels = dict(coord._state["gpio_labels"])

    coord._process_gpio_full(["not", "a", "dict"])

    assert coord._state["gpio"] == before_gpio
    assert coord._state["gpio_model"] == before_model
    assert coord._state["gpio_labels"] == before_labels


def test_unknown_event_type_is_ignored():
    coord = make_coordinator(FakeClient())
    coord.async_update_listeners = Mock()
    before = {k: (dict(v) if isinstance(v, dict) else v) for k, v in coord._state.items()}

    coord._process_ws_message({"event_type": "ocr", "event": {"enabled": False}})

    assert coord._state == before
    coord.async_update_listeners.assert_not_called()


def test_loop_event_is_ignored():
    coord = make_coordinator(FakeClient())
    coord.async_update_listeners = Mock()

    coord._process_ws_message({"event_type": "loop", "event": {"version": {"major": 4}}})

    coord.async_update_listeners.assert_not_called()


# --- (e) gotcha #1: WS path never calls async_set_updated_data --------------


@pytest.mark.asyncio
async def test_ws_path_uses_update_listeners_not_set_updated_data():
    client = FakeClient()
    client.ws_to_return = FakeWS(
        [
            FakeWSMsg(aiohttp.WSMsgType.TEXT, {"event_type": "atx", "event": {"busy": True}}),
            FakeWSMsg(aiohttp.WSMsgType.CLOSED),
        ]
    )
    coord = make_coordinator(client)
    update_listener_calls: list[dict] = []
    coord.async_update_listeners = lambda: update_listener_calls.append(dict(coord._state))
    coord.async_set_updated_data = Mock(
        side_effect=AssertionError("must never call async_set_updated_data from the WS path")
    )

    await coord._ws_connect_and_listen()

    assert len(update_listener_calls) >= 2  # ws_connected=True push + atx event push
    assert coord.data["atx"]["busy"] is True
    coord.async_set_updated_data.assert_not_called()


# --- (f) 6h upgrade/compare throttle -----------------------------------------


@pytest.mark.asyncio
async def test_upgrade_compare_throttled_across_immediate_cycles():
    client = FakeClient()
    coord = make_coordinator(client)

    await coord._async_update_data()
    assert client.calls["get_upgrade_compare"] == 1

    await coord._async_update_data()
    assert client.calls["get_upgrade_compare"] == 1  # not re-fetched immediately


# --- (g) atx_enabled reflects the live (no ATX board) shape ------------------


@pytest.mark.asyncio
async def test_atx_enabled_false_for_live_shape():
    client = FakeClient()
    coord = make_coordinator(client)

    await coord._async_update_data()

    assert coord.atx_enabled is False


# --- WS loop: auth / rate-limit / generic-reconnect behavior -----------------


@pytest.mark.asyncio
async def test_ws_loop_auth_error_stops_forever_and_starts_reauth(monkeypatch):
    client = FakeClient()
    client.fail_always("connect_ws", CometAuthError("bad token"))
    coord = make_coordinator(client)

    sleep_calls: list[float] = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    await coord._ws_loop()

    assert coord.entry.async_start_reauth_calls == 1
    assert client.calls["connect_ws"] == 1  # no retry after auth failure
    assert sleep_calls == []
    assert coord.ws_connected is False


@pytest.mark.asyncio
async def test_ws_loop_rate_limit_waits_remaining_time_not_reconnect_delay(monkeypatch):
    client = FakeClient()
    client.fail_always("connect_ws", CometRateLimitError(42))
    coord = make_coordinator(client)
    coord.entry.options[CONF_WS_RECONNECT_DELAY] = 5

    sleep_calls: list[float] = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)
        raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await coord._ws_loop()

    assert sleep_calls == [42]  # remaining_time, NOT the configured reconnect delay (5)
    assert coord.entry.async_start_reauth_calls == 0


@pytest.mark.asyncio
async def test_ws_loop_generic_error_uses_configured_reconnect_delay(monkeypatch):
    client = FakeClient()
    client.fail_always("connect_ws", CometConnectionError("down"))
    coord = make_coordinator(client)
    coord.entry.options[CONF_WS_RECONNECT_DELAY] = 9

    sleep_calls: list[float] = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)
        raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await coord._ws_loop()

    assert sleep_calls == [9]
    assert coord.entry.async_start_reauth_calls == 0


@pytest.mark.asyncio
async def test_ws_reconnect_after_mid_listen_error_triggers_refresh(monkeypatch):
    """A connection that dies mid-listen (not via a clean CLOSE) still counts
    as "had a previous connection" -- the next reconnect must still trigger
    `async_request_refresh`. Regression for `had_connection` only being set
    in the loop's clean-exit branch.
    """
    client = FakeClient()
    first_ws = FakeWSRaisingAfterOne(
        FakeWSMsg(aiohttp.WSMsgType.TEXT, {"event_type": "atx", "event": {"busy": True}}),
        CometConnectionError("dropped"),
    )
    second_ws = FakeWS([FakeWSMsg(aiohttp.WSMsgType.CLOSED)])
    client.ws_sequence = [first_ws, second_ws]
    coord = make_coordinator(client)

    refresh_calls: list[bool] = []

    async def fake_refresh():
        refresh_calls.append(True)

    coord.async_request_refresh = fake_refresh

    sleep_calls: list[float] = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)
        if len(sleep_calls) >= 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    with pytest.raises(asyncio.CancelledError):
        await coord._ws_loop()

    assert client.calls["connect_ws"] == 2
    await asyncio.gather(*coord.hass.tasks)  # refresh runs as a background task
    # Exactly once: not on the first-ever connect, but on the reconnect that
    # follows the mid-listen drop.
    assert refresh_calls == [True]
    assert first_ws.closed is True
    assert second_ws.closed is True


# --- async_start / async_stop --------------------------------------------------


@pytest.mark.asyncio
async def test_async_stop_awaits_cancelled_task_before_closing_and_is_idempotent():
    client = FakeClient()
    coord = make_coordinator(client)
    order: list[str] = []

    async def _never_ending():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            # Only recorded once cancellation is actually delivered and
            # handled -- i.e. once `async_stop` has awaited the task.
            order.append("task_cancelled")
            raise

    class _WS:
        def __init__(self):
            self.closed = False

        async def close(self):
            order.append("close")
            self.closed = True

    task = asyncio.ensure_future(_never_ending())
    # Let the task actually start and reach `await asyncio.sleep(3600)` --
    # cancelling a task before its first step never runs its body at all
    # (no try/except), which would make this test pass for the wrong reason.
    await asyncio.sleep(0)
    coord._ws_task = task
    coord._ws = _WS()

    await coord.async_stop()

    assert order == ["task_cancelled", "close"]  # cancelled+awaited BEFORE the socket closes
    assert task.cancelled()
    assert coord._ws_task is None
    assert coord._ws is None

    # Idempotent: calling again is a no-op, no error.
    await coord.async_stop()
    assert order == ["task_cancelled", "close"]


# --- entity.py ----------------------------------------------------------------


def test_comet_entity_device_info_from_parsers():
    client = FakeClient()
    coord = make_coordinator(client)
    coord.data = {
        "info": {"system": {"platform": {"model": "v3", "serial": "SN-LIVE-1"}}},
        "glinet": {
            "upgrade_version": UPGRADE_VERSION_RESULT,
            "network": NETWORK_RESULT,
        },
    }

    entity = CometEntity(coord, coord.entry)
    info = entity.device_info

    assert info["model"] == "RM1PE"
    assert info["sw_version"] == "V1.9.1 release1"
    assert info["serial_number"] == "SN-LIVE-1"
    assert info["connections"] == {("mac", "AA:BB:CC:DD:EE:FF")}
    assert info["configuration_url"] == "https://10.0.0.5"
    assert info["manufacturer"] == "GL.iNet"


def test_comet_atx_entity_available_requires_atx_enabled():
    client = FakeClient()
    coord = make_coordinator(client)
    coord.data = {}
    coord._state["atx"] = {"enabled": False}

    entity = CometAtxEntity(coord, coord.entry)
    assert entity.available is False

    coord._state["atx"] = {"enabled": True}
    assert entity.available is True


def test_gpio_entities_are_comet_gpio_entity_subclasses():
    """Proof for item 1's dedupe: all three GPIO entity classes share one base."""
    from custom_components.glinet_comet.binary_sensor import (
        CometGpioInputBinarySensor,
    )
    from custom_components.glinet_comet.button import CometGpioPulseButton
    from custom_components.glinet_comet.entity import CometGpioEntity
    from custom_components.glinet_comet.switch import CometGpioSwitch

    assert issubclass(CometGpioInputBinarySensor, CometGpioEntity)
    assert issubclass(CometGpioSwitch, CometGpioEntity)
    assert issubclass(CometGpioPulseButton, CometGpioEntity)


# --- review fixes: ws frames, availability, device_info, push_partial --------


class _BadJsonMsg:
    type = aiohttp.WSMsgType.TEXT

    def json(self):
        raise ValueError("bad json")


@pytest.mark.asyncio
async def test_ws_bad_frames_are_skipped_without_reconnect():
    client = FakeClient()
    client.ws_to_return = FakeWS(
        [
            _BadJsonMsg(),
            FakeWSMsg(aiohttp.WSMsgType.TEXT, [1, 2]),
            FakeWSMsg(aiohttp.WSMsgType.TEXT, {"event_type": "atx", "event": {"busy": True}}),
            FakeWSMsg(aiohttp.WSMsgType.CLOSED),
        ]
    )
    coord = make_coordinator(client)

    await coord._ws_connect_and_listen()

    assert coord.data["atx"]["busy"] is True


def test_ws_connected_keeps_ws_backed_entity_available_only():
    coord = make_coordinator(FakeClient())
    coord.data = {"ws_connected": True}
    coord.last_update_success = False
    ws_entity = CometEntity(coord, coord.entry)
    poll_entity = CometEntity(coord, coord.entry)
    poll_entity._ws_backed = False

    assert ws_entity.available is True
    assert poll_entity.available is False


def test_device_info_is_live():
    coord = make_coordinator(FakeClient())
    coord.data = {"glinet": {"upgrade_version": UPGRADE_VERSION_RESULT}}
    entity = CometEntity(coord, coord.entry)
    assert entity.device_info["sw_version"] == "V1.9.1 release1"
    coord.data = {"glinet": {"upgrade_version": {**UPGRADE_VERSION_RESULT, "version": "V2.0"}}}
    assert entity.device_info["sw_version"] == "V2.0"


def test_push_partial_merges_and_publishes_without_set_updated_data():
    coord = make_coordinator(FakeClient())
    coord.async_set_updated_data = Mock(side_effect=AssertionError("no"))
    coord._state["msd"] = {"drive": {"image": "a", "connected": False}}

    coord.push_partial("msd", {"drive": {"connected": True}})

    assert coord.data["msd"]["drive"] == {"image": "a", "connected": True}


@pytest.mark.asyncio
async def test_slow_gated_reads_skipped_within_interval():
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()
    await coord._async_update_data()
    for name in ("get_info_system", "get_upgrade_version", "get_upgrade_compare"):
        assert client.calls[name] == 1, name
    assert client.calls["get_hostname"] == 1
    # network is never gated: an IP change must show within a cycle.
    assert client.calls["get_network_config"] == 2
    # Past the interval the gated reads happen again.
    for key in list(coord._slow_last):
        coord._slow_last[key] -= 7 * 3600
    await coord._async_update_data()
    assert client.calls["get_info_system"] == 2
    assert client.calls["get_upgrade_version"] == 2


@pytest.mark.asyncio
async def test_unexpected_exception_logged_once_at_warning(caplog):
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()

    async def boom():
        raise RuntimeError("kaboom")

    client.get_hid = boom
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="custom_components.glinet_comet.coordinator"):
        await coord._async_update_data()
        await coord._async_update_data()
    recs = [r for r in caplog.records if "raised unexpectedly" in r.getMessage()]
    assert [r.levelno for r in recs] == [logging.WARNING, logging.DEBUG]


@pytest.mark.asyncio
async def test_ws_backoff_grows_caps_and_warns_once(monkeypatch, caplog):
    client = FakeClient()
    coord = make_coordinator(client)
    coord._state["ws_connected"] = True
    pushes: list[bool] = []
    coord._push_state = lambda: pushes.append(True)

    async def failing_connect(stream=True):
        raise CometConnectionError("down")

    client.connect_ws = failing_connect
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 9:
            raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    with caplog.at_level(logging.DEBUG, logger="custom_components.glinet_comet.coordinator"):
        with pytest.raises(asyncio.CancelledError):
            await coord._ws_loop()
    assert sleeps == [5, 10, 20, 40, 80, 160, 300, 300, 300]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert len(pushes) == 1


@pytest.mark.asyncio
async def test_ws_backoff_only_resets_after_stable_connection(monkeypatch):
    """A socket that accepts the handshake and drops at once must still back off."""
    import custom_components.glinet_comet.coordinator as coord_mod

    clock = [1000.0]
    monkeypatch.setattr(coord_mod, "monotonic", lambda: clock[0])

    class _DropsImmediately(FakeWSRaisingAfterOne):
        def __init__(self, uptime: float = 0.0) -> None:
            super().__init__(None, CometConnectionError("dropped"))
            self._uptime = uptime

        async def __anext__(self):
            clock[0] += self._uptime  # time the connection stayed up
            raise self._exc

    client = FakeClient()
    # The 4th connection survives 120s before dropping; the others drop at once.
    client.ws_sequence = [_DropsImmediately(120.0 if i == 3 else 0.0) for i in range(6)]
    coord = make_coordinator(client)
    coord._push_state = lambda: None

    async def fake_refresh():
        pass

    coord.async_request_refresh = fake_refresh
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 5:
            raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        await coord._ws_loop()
    assert sleeps == [5, 10, 20, 5, 10]


# --- switch (Comet X) and info.health ----------------------------------------


@pytest.mark.asyncio
async def test_switch_and_health_reads_land_in_state():
    coord = make_coordinator(FakeClient())

    state = await coord._async_update_data()

    assert state["switch_model"] == SWITCH_RESULT["model"]
    assert "model" not in state["switch"]
    assert state["switch"]["summary"]["active_id"] == "1.1"
    assert state["info"]["health"]["cpu"]["percent"] == 30


@pytest.mark.asyncio
async def test_switch_404_and_health_400_mark_unsupported():
    client = FakeClient()
    client.fail_always("get_switch", CometApiError("nf", status=404))
    client.fail_always("get_info_health", CometApiError("bad", status=400))
    coord = make_coordinator(client)

    state = await coord._async_update_data()
    assert {"switch", "health"} <= set(state["unsupported"])
    await coord._async_update_data()

    assert client.calls["get_switch"] == 1
    assert client.calls["get_info_health"] == 1
    assert state["switch"] == {} and state["switch_model"] == {}


def test_switch_frame_then_delta_replaces_lists_and_keeps_model():
    coord = make_coordinator(FakeClient())
    coord._process_ws_message({"event_type": "switch", "event": copy.deepcopy(SWITCH_RESULT)})
    model = coord._state["switch_model"]

    coord._process_ws_message(
        {
            "event_type": "switch",
            "event": {
                "summary": {"active_id": "1.2"},
                "video": {"links": [False, True, False, False]},
            },
        }
    )

    assert coord._state["switch_model"] is model
    assert coord._state["switch"]["summary"] == {
        "active_id": "1.2",
        "active_port": 0,
        "synced": True,
    }
    assert coord._state["switch"]["video"]["links"] == [False, True, False, False]
    assert coord._state["switch"]["usb_otg"]["links"][0] is True


def test_switch_model_frame_replaces_switch_model_identity():
    coord = make_coordinator(FakeClient())
    coord._process_ws_message({"event_type": "switch", "event": copy.deepcopy(SWITCH_RESULT)})
    old = coord._state["switch_model"]

    new_model = {"ports": [{"id": "1.1", "channel": 0, "name": "NAS"}]}
    coord._process_ws_message({"event_type": "switch", "event": {"model": new_model}})

    assert coord._state["switch_model"] is new_model
    assert coord._state["switch_model"] is not old
    assert coord._state["switch"]["summary"]["active_id"] == "1.1"


def test_switch_non_dict_model_and_event_ignored():
    coord = make_coordinator(FakeClient())
    coord._process_switch_event({"model": [1]})
    coord._process_switch_event([1])  # type: ignore[arg-type]
    assert coord._state["switch_model"] == {}


def test_keep_video_active_defaults_off():
    from custom_components.glinet_comet.const import DEFAULT_KEEP_VIDEO_ACTIVE

    assert DEFAULT_KEEP_VIDEO_ACTIVE is False
    assert make_coordinator(FakeClient())._keep_video_active is False


def test_wake_device_defaults_off():
    from custom_components.glinet_comet.const import DEFAULT_WAKE_DEVICE

    assert DEFAULT_WAKE_DEVICE is False
    assert make_coordinator(FakeClient()).wake_device is False


# --- change detection / registry sync / ws-gated polls ------------------------


def _ws_frame_listener_count(coord, frame):
    calls = []
    coord.async_update_listeners = lambda: calls.append(1)
    coord._process_ws_message(frame)
    return len(calls)


def test_identical_ws_frame_does_not_notify_listeners():
    coord = make_coordinator(FakeClient())
    frame = {"event_type": "atx", "event": {"busy": True, "leds": {"hdd": False}}}
    assert _ws_frame_listener_count(coord, frame) == 1
    assert _ws_frame_listener_count(coord, frame) == 0
    frame2 = {"event_type": "atx", "event": {"busy": False}}
    assert _ws_frame_listener_count(coord, frame2) == 1


def test_identical_msd_storage_and_switch_model_frames_do_not_notify():
    coord = make_coordinator(FakeClient())
    msd = {"event_type": "msd", "event": {"storage": {"images": {"a": 1}}}}
    sw = {"event_type": "switch", "event": {"model": {"ports": []}, "summary": {"x": 1}}}
    for frame in (msd, sw):
        assert _ws_frame_listener_count(coord, frame) == 1
        assert _ws_frame_listener_count(coord, frame) == 0
    msd["event"] = {"storage": {"images": {}}}
    assert _ws_frame_listener_count(coord, msd) == 1


def test_deep_merge_reports_change():
    from custom_components.glinet_comet.coordinator import _deep_merge

    d = {"a": {"b": 1}, "l": [1]}
    assert _deep_merge(d, {"a": {"b": 1}, "l": [1]}) is False
    assert _deep_merge(d, {"a": {"b": 2}}) is True
    assert _deep_merge(d, {"l": [1, 2]}) is True


@pytest.mark.asyncio
async def test_sw_version_change_updates_device_registry(monkeypatch):
    from custom_components.glinet_comet import coordinator as mod

    registry = Mock()
    registry.async_get_device.return_value = Mock(id="dev1")
    monkeypatch.setattr(mod.dr, "async_get", lambda hass: registry)
    coord = make_coordinator(FakeClient())
    await coord._async_update_data()
    await coord._async_update_data()
    registry.async_update_device.assert_not_called()
    coord._state["glinet"]["upgrade_version"] = {"version": "V9"}
    await coord._async_update_data()
    registry.async_get_device.assert_called_with(
        identifiers={("glinet_comet", "test_entry")}
    )
    registry.async_update_device.assert_called_once_with("dev1", sw_version="V9")
    await coord._async_update_data()
    registry.async_update_device.assert_called_once()


@pytest.mark.asyncio
async def test_sw_version_change_without_device_is_silent(monkeypatch):
    from custom_components.glinet_comet import coordinator as mod

    registry = Mock()
    registry.async_get_device.return_value = None
    monkeypatch.setattr(mod.dr, "async_get", lambda hass: registry)
    coord = make_coordinator(FakeClient())
    await coord._async_update_data()
    coord._state["glinet"]["upgrade_version"] = {"version": "V9"}
    await coord._async_update_data()
    registry.async_update_device.assert_not_called()


@pytest.mark.asyncio
async def test_hid_streamer_skipped_while_ws_connected_but_failure_tier_holds():
    client = FakeClient()
    coord = make_coordinator(client)
    coord._state["ws_connected"] = True
    await coord._async_update_data()
    assert "get_hid" not in client.calls and "get_streamer" not in client.calls
    assert client.calls["get_atx"] == 1 and client.calls["get_msd"] == 1
    assert coord._had_successful_cycle
    # "all failed" considers only issued reads (atx, msd; info_system gated out).
    client.fail_always("get_atx", CometApiError("x", status=500))
    client.fail_always("get_info_system", CometApiError("x", status=500))
    client.fail_always("get_msd", CometApiError("x", status=500))
    coord._slow_last.clear()
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    # Socket down: polled again.
    coord._state["ws_connected"] = False
    client2 = FakeClient()
    coord2 = make_coordinator(client2)
    await coord2._async_update_data()
    assert client2.calls["get_hid"] == 1 and client2.calls["get_streamer"] == 1


@pytest.mark.asyncio
async def test_hostname_gated_and_rearmed_on_ws_reconnect():
    client = FakeClient()
    coord = make_coordinator(client)
    coord._ws_has_connected_once = True
    client.ws_to_return = FakeWS([FakeWSMsg(aiohttp.WSMsgType.CLOSED)])
    await coord._async_update_data()
    assert "hostname" in coord._slow_last
    await coord._ws_connect_and_listen()
    assert "hostname" not in coord._slow_last


@pytest.mark.asyncio
async def test_async_stop_cancels_ws_task_before_video_stop():
    coord = make_coordinator(FakeClient())
    order: list[str] = []

    async def _never_ending():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            order.append("ws_cancelled")
            raise

    class _Video:
        async def stop(self):
            order.append("video_stop")

    task = asyncio.ensure_future(_never_ending())
    await asyncio.sleep(0)
    coord._ws_task = task
    coord.video = _Video()

    await coord.async_stop()

    assert order == ["ws_cancelled", "video_stop"]


def test_ws_backoff_exponent_capped_no_overflow():
    coord = make_coordinator(FakeClient())
    coord._ws_failures = 5000
    assert coord._next_ws_delay() <= 300


@pytest.mark.asyncio
async def test_slow_read_skipped_when_ws_frame_applied_meanwhile():
    client = FakeClient()
    coord = make_coordinator(client)
    await coord._async_update_data()
    orig = client.get_gpio

    async def slow_gpio():
        res = await orig()
        # a newer WS gpio frame lands while the GET is in flight
        coord._process_ws_message({"event_type": "gpio", "event": {"state": {"inputs": {}, "outputs": {}}}})
        return res

    client.get_gpio = slow_gpio
    applied: list[str] = []
    real = coord._apply_read
    coord._apply_read = lambda k, r: (applied.append(k), real(k, r))[1]
    await coord._async_update_data()
    assert "gpio" not in applied and "atx" in applied


async def test_health_frame_does_not_supersede_info_system_read():
    client = FakeClient()
    coord = make_coordinator(client)
    orig = client.get_info

    async def get_info(fields):
        res = await orig(fields)
        if fields == "system":
            coord._process_ws_message(
                {"event_type": "info", "event": {"health": {"cpu": {"percent": 5}}}}
            )
        return res

    client.get_info = get_info
    applied: list[str] = []
    real = coord._apply_read
    coord._apply_read = lambda k, r: (applied.append(k), real(k, r))[1]
    await coord._async_update_data()
    assert "info_system" in applied
    assert "info_system" in coord._slow_last


async def test_superseded_slow_read_not_stamped():
    client = FakeClient()
    coord = make_coordinator(client)
    orig = client.get_info

    async def get_info(fields):
        res = await orig(fields)
        if fields == "system":
            coord._process_ws_message(
                {"event_type": "info", "event": {"system": {"kernel": {}}}}
            )
        return res

    client.get_info = get_info
    await coord._async_update_data()
    assert "info_system" not in coord._slow_last


# --- Login rejected while the Comet boots: one delayed retry -----------------

from custom_components.glinet_comet import api as _api_mod  # noqa: E402
from custom_components.glinet_comet import coordinator as _coord_mod  # noqa: E402
from custom_components.glinet_comet.api import CometApiClient  # noqa: E402


class _LoginResp:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return {"ok": True, "result": {"token": "NEW"}}


class _LoginSession:
    """Scripted login POSTs: 403 or 200; counts every POST."""

    def __init__(self, script):
        self.script = list(script)
        self.posts = 0

    def request(self, method, url, **kwargs):
        self.posts += 1
        return _LoginResp(self.script.pop(0) if self.script else 403)


class AuthClient(FakeClient):
    """FakeClient whose every call goes through the real token/login logic."""

    def __init__(self, script, **kw) -> None:
        super().__init__()
        self.session = _LoginSession(script)
        self.api = CometApiClient(self.session, "10.0.0.5", "admin", "pw", **kw)
        self.api._token = "OLD"  # stale: the device rebooted
        self.ws_to_return = FakeWS([])

    login_rejections = property(lambda self: self.api.login_rejections)
    login_gen = property(lambda self: self.api.login_gen)

    def hold_login(self, seconds):
        self.api.hold_login(seconds)

    async def _call(self, name, result):
        token = await self.api._get_token()
        if token == "OLD":
            await self.api._reauth(token)  # what a 401/403 would trigger
        return await super()._call(name, result)


class Clock:
    def __init__(self, monkeypatch) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self.stop_after: int | None = None
        for mod in (_api_mod, _coord_mod):
            monkeypatch.setattr(mod, "monotonic", lambda: self.now)
        monkeypatch.setattr(_coord_mod, "AUTH_RETRY_DELAY", 40)
        monkeypatch.setattr(asyncio, "sleep", self.sleep)

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.stop_after is not None and len(self.sleeps) >= self.stop_after:
            raise asyncio.CancelledError()


def _offline_coord(script, monkeypatch, *, offline=True, **kw):
    client = AuthClient(script, **kw)
    coord = make_coordinator(client)
    coord._was_offline = offline
    return coord, client, Clock(monkeypatch)


@pytest.mark.asyncio
async def test_ws_rejected_login_after_offline_retries_once_and_recovers(monkeypatch):
    coord, client, clock = _offline_coord([403, 200], monkeypatch)
    clock.stop_after = 2  # 1: auth wait, 2: reconnect delay after the good connect
    with pytest.raises(asyncio.CancelledError):
        await coord._ws_loop()
    assert clock.sleeps[0] == 40 + 1
    assert client.session.posts == 2
    assert coord.entry.async_start_reauth_calls == 0
    assert client.login_rejections == 0


@pytest.mark.asyncio
async def test_ws_two_rejections_start_reauth(monkeypatch):
    coord, client, clock = _offline_coord([403, 403], monkeypatch)
    await coord._ws_loop()
    assert clock.sleeps == [41]
    assert client.session.posts == 2
    assert coord.entry.async_start_reauth_calls == 1


@pytest.mark.asyncio
async def test_poll_deferred_then_recovers(monkeypatch):
    coord, client, clock = _offline_coord([403, 200], monkeypatch)
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    assert client.session.posts == 1  # burst of reads, one login
    clock.now += 41
    await coord._async_update_data()
    assert client.session.posts == 2


@pytest.mark.asyncio
async def test_poll_second_rejection_raises_auth_failed(monkeypatch):
    coord, client, clock = _offline_coord([403, 403], monkeypatch)
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    clock.now += 41
    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_update_data()
    assert client.session.posts == 2


@pytest.mark.asyncio
async def test_concurrent_callers_during_hold_cause_no_extra_post(monkeypatch):
    coord, client, clock = _offline_coord([403, 200, 200, 200], monkeypatch)
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    results = await asyncio.gather(
        coord._async_update_data(),
        client.connect_ws(),  # WS reconnect
        client.get_atx(),  # a button press
        return_exceptions=True,
    )
    assert all(isinstance(r, CometAuthError | UpdateFailed) for r in results)
    assert client.session.posts == 1
    clock.now += 41
    await coord._async_update_data()
    assert client.session.posts == 2


@pytest.mark.asyncio
async def test_hold_not_extended_by_repeated_errors(monkeypatch):
    coord, client, clock = _offline_coord([403, 200], monkeypatch)
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    until, api_until = coord._auth_hold_until, client.api._login_hold_until
    clock.now += 3
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    assert coord._auth_hold_until == until
    assert client.api._login_hold_until == api_until


@pytest.mark.asyncio
async def test_no_prior_offline_reauths_immediately(monkeypatch):
    coord, client, clock = _offline_coord([403], monkeypatch, offline=False)
    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_update_data()
    coord2, client2, _ = _offline_coord([403], monkeypatch, offline=False)
    await coord2._ws_loop()
    assert coord2.entry.async_start_reauth_calls == 1
    assert client.session.posts == client2.session.posts == 1


@pytest.mark.asyncio
async def test_invalid_totp_secret_reauths_immediately(monkeypatch):
    coord, client, _ = _offline_coord(
        [200], monkeypatch, totp_secret="!!notbase32!!"
    )
    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_update_data()
    assert client.session.posts == 0
