"""Tests for the firmware update entity."""

from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from custom_components.glinet_comet import update as upd
from custom_components.glinet_comet.api import (
    CometApiError,
    CometAuthError,
    CometConnectionError,
)
from custom_components.glinet_comet.coordinator import CometDataUpdateCoordinator
from custom_components.glinet_comet.update import CometFirmwareUpdate


class FakeEntry:
    entry_id = "test_entry"
    title = "Comet Test"
    data = {"host": "10.0.0.5"}
    options: dict = {}


class FakeHass:
    def async_create_background_task(self, coro, name):
        return asyncio.get_running_loop().create_task(coro)


def make(data):
    coord = CometDataUpdateCoordinator(FakeHass(), FakeEntry(), object())
    coord.data = data
    return CometFirmwareUpdate(coord, coord.entry)


DATA = {
    "glinet": {
        "upgrade_version": {"version": "V1.9.1"},
        "upgrade_compare": {
            "local_version": "V1.9.1",
            "server_version": "V2.0.0",
            "release_note": "## New\n\n  Stuff   here",
            "beta_version": "V2.1b",
        },
    }
}


def test_versions_and_notes():
    e = make(DATA)
    assert e._attr_unique_id == "test_entry_firmware"
    assert e.installed_version == "V1.9.1"
    assert e.latest_version == "V2.0.0"
    assert e.release_summary == "## New Stuff here"
    assert e.extra_state_attributes == {"beta_version": "V2.1b"}
    assert e.in_progress is False
    assert e._ws_backed is False


def test_latest_falls_back_to_installed_and_empty():
    e = make({"glinet": {"upgrade_version": {"version": "V1.9.1"}}})
    assert e.latest_version == "V1.9.1"
    assert e.release_summary is None
    assert e.extra_state_attributes is None
    e = make({})
    assert e.installed_version is None


def test_supports_install_and_progress():
    assert CometFirmwareUpdate._attr_supported_features
    assert "async_install" in CometFirmwareUpdate.__dict__


class FakeClient:
    def __init__(self, infos, start=None, total=1000):
        self.infos = list(infos)
        self.start = start
        self.total = total
        self.start_calls = 0
        self.info_calls = 0

    async def upgrade_download(self):
        return self.total

    async def get_upgrade_download_info(self):
        self.info_calls += 1
        item = self.infos.pop(0) if len(self.infos) > 1 else self.infos[0]
        if isinstance(item, Exception):
            raise item
        return item

    async def upgrade_start(self):
        self.start_calls += 1
        if self.start:
            raise self.start


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(upd, "DOWNLOAD_POLL_INTERVAL", 0)
    monkeypatch.setattr(upd, "DOWNLOAD_STALL_TIMEOUT", 0.05)
    monkeypatch.setattr(upd, "WATCH_POLL_INTERVAL", 0.001)
    monkeypatch.setattr(upd, "WATCH_TIMEOUT", 0.05)


def make_inst(client):
    e = make(DATA)
    e.coordinator.client = client
    e.hass = FakeHass()
    e.entity_id = "update.comet_firmware"
    e.states = []
    e.async_write_ha_state = lambda: e.states.append(
        (e._installing, e._attr_update_percentage)
    )
    return e


def bump(e):
    e.coordinator.data = {
        "glinet": {"upgrade_version": {"version": "V2.0.0"},
                   "upgrade_compare": {"local_version": "V2.0.0",
                                       "server_version": "V2.0.0"}}
    }


async def test_install_success():
    c = FakeClient([{"size": 500, "total_size": 1000}, {"size": 1000, "total_size": 1000}])
    e = make_inst(c)
    await e.async_install(None, False)
    assert e.in_progress and c.start_calls == 1
    assert (True, 50) in e.states and (True, 100) in e.states
    assert e.available
    bump(e)
    await e._watch_task
    assert not e.in_progress and e._attr_update_percentage is None


async def test_zero_total_uses_fallback_and_caps():
    c = FakeClient([{"size": 700, "total_size": 0}, {"size": 5000, "total_size": "x"}])
    e = make_inst(c)
    await e.async_install(None, False)
    assert (True, 70) in e.states and (True, 100) in e.states
    bump(e)
    await e._watch_task


async def test_stalled_download():
    c = FakeClient([{"size": 10, "total_size": 1000}])
    e = make_inst(c)
    with pytest.raises(upd.HomeAssistantError):
        await e.async_install(None, False)
    assert c.start_calls == 0 and not e.in_progress


async def test_upgrade_failed_in_200():
    c = FakeClient([{"size": 1000, "total_size": 1000}],
                   start=CometApiError("Upgrade failed: bad", status=200))
    e = make_inst(c)
    with pytest.raises(upd.HomeAssistantError):
        await e.async_install(None, False)
    assert not e.in_progress and e._watch_task is None


async def test_auth_error_aborts_after_one_attempt():
    c = FakeClient([CometAuthError("no")])
    e = make_inst(c)
    with pytest.raises(upd.HomeAssistantError):
        await e.async_install(None, False)
    assert c.info_calls == 1 and not e.in_progress


async def test_connection_error_during_poll_tolerated():
    c = FakeClient([CometConnectionError("x"), {"size": 1000, "total_size": 1000}])
    e = make_inst(c)
    await e.async_install(None, False)
    bump(e)
    await e._watch_task


@pytest.mark.parametrize("status", [502, 504, None])
async def test_ambiguous_start(status):
    err = CometConnectionError("drop") if status is None else CometApiError("x", status=status)
    c = FakeClient([{"size": 1000, "total_size": 1000}], start=err)
    e = make_inst(c)
    await e.async_install(None, False)
    assert e.in_progress
    bump(e)
    await e._watch_task


async def test_other_start_status_raises():
    c = FakeClient([{"size": 1000, "total_size": 1000}], start=CometApiError("x", status=500))
    e = make_inst(c)
    with pytest.raises(upd.HomeAssistantError):
        await e.async_install(None, False)
    assert not e.in_progress


async def test_version_never_changes_clears_flags():
    c = FakeClient([{"size": 1000, "total_size": 1000}])
    e = make_inst(c)
    await e.async_install(None, False)
    await e._watch_task
    assert not e.in_progress and e._attr_update_percentage is None


async def test_cancel_in_foreground_clears_flags():
    class Slow(FakeClient):
        async def upgrade_download(self):
            await asyncio.sleep(10)

    e = make_inst(Slow([{}]))
    t = asyncio.ensure_future(e.async_install(None, False))
    await asyncio.sleep(0.01)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert not e.in_progress


async def test_refuses_second_press_and_up_to_date():
    e = make_inst(FakeClient([{}]))
    e._installing = True
    with pytest.raises(upd.HomeAssistantError):
        await e.async_install(None, False)
    e = make_inst(FakeClient([{}]))
    bump(e)
    with pytest.raises(upd.HomeAssistantError):
        await e.async_install(None, False)
    assert not e.in_progress


async def test_refuses_when_only_cached_compare_is_stale():
    """Right after a flash, upgrade_compare still carries the old local_version."""
    client = FakeClient([{}])
    e = make_inst(client)
    bump(e)
    e.coordinator.data["glinet"]["upgrade_compare"]["local_version"] = "V1.9.1"
    with pytest.raises(upd.HomeAssistantError, match="already up to date"):
        await e.async_install(None, False)
    assert client.start_calls == 0
