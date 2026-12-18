"""Field extraction from the GL.iNet Comet coordinator state.

The exact key layout can vary across firmware revisions, so every value an
entity reads is extracted here via a list of candidate dotted paths with
fallbacks -- one place to adjust if a field path differs on a given unit.
Each helper returns ``None`` (never raises) when nothing matches, so entities
show ``unknown`` rather than crashing. This module has no Home Assistant
imports -- it operates purely on the coordinator's ``dict`` state.
"""

from __future__ import annotations

from collections import Counter
from typing import Any


def _dig(data: Any, path: str) -> Any:
    """Follow a dotted path; list indices allowed as numbers (e.g. ``a.0.b``)."""
    current = data
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            idx = int(part)
            current = current[idx] if idx < len(current) else None
        else:
            return None
        if current is None:
            return None
    return current


def first_path(data: Any, *paths: str) -> Any:
    """Return the first non-None value among the candidate dotted paths."""
    for path in paths:
        value = _dig(data, path)
        if value is not None:
            return value
    return None


# --- Device identity ---------------------------------------------------------
# ``glinet.*`` holds the raw ``result`` bodies of the GL.iNet-specific reads
# (hostname/network/upgrade_version/upgrade_compare); ``info.*`` holds the
# merged kvmd ``info`` sections (system/auth/meta/extras/hw).


def device_model(data: dict[str, Any]) -> str | None:
    """Return the device model string (e.g. ``RM1PE``)."""
    return _as_str(
        first_path(data, "glinet.upgrade_version.model", "info.system.platform.model")
    )


def firmware_version(data: dict[str, Any]) -> str | None:
    """Return the installed firmware version string."""
    return _as_str(
        first_path(
            data,
            "glinet.upgrade_version.version",
            "glinet.upgrade_compare.local_version",
        )
    )


def serial(data: dict[str, Any]) -> str | None:
    """Return the device serial number."""
    return _as_str(_dig(data, "info.system.platform.serial"))


def mac_address(data: dict[str, Any]) -> str | None:
    """Return the device's network MAC address."""
    return _as_str(
        first_path(
            data, "glinet.network.config.mac_address", "glinet.network.mac_address"
        )
    )


def _as_bool(value: Any) -> bool | None:
    """Return ``value`` if it's a real bool, else ``None`` (rejects 0/1/etc.)."""
    return value if isinstance(value, bool) else None


def _as_int(value: Any) -> int | None:
    """Return ``value`` if it's a real int (not a bool), else ``None``."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _as_str(value: Any) -> str | None:
    """Return ``value`` if it's a non-empty string, else ``None``."""
    return value if isinstance(value, str) and value else None


# --- ATX ----------------------------------------------------------------


def atx_enabled(data: dict[str, Any]) -> bool | None:
    """Return whether an ATX board is attached/enabled on this unit."""
    return _as_bool(_dig(data, "atx.enabled"))


def atx_busy(data: dict[str, Any]) -> bool | None:
    """Return whether the ATX subsystem is currently busy."""
    return _as_bool(_dig(data, "atx.busy"))


def atx_power_on(data: dict[str, Any]) -> bool | None:
    """Return True/False for ``atx.power`` (``"on"``/``"off"``), None if missing."""
    value = _dig(data, "atx.power")
    if not isinstance(value, str):
        return None
    return value == "on"


def atx_hdd_active(data: dict[str, Any]) -> bool | None:
    """Return whether the ATX HDD activity LED is lit."""
    return _as_bool(_dig(data, "atx.leds.hdd"))


# --- Video / streamer -----------------------------------------------------
# ``streamer.streamer`` is the live subsystem snapshot and can be ``null``
# (streamer subsystem down/idle) -- every helper here must null-check it.


def streamer_running(data: dict[str, Any]) -> bool:
    """Return whether the streamer subsystem is currently up."""
    return isinstance(_dig(data, "streamer.streamer"), dict)


def hdmi_signal(data: dict[str, Any]) -> bool | None:
    """Return HDMI input signal presence, preferring ``hdmi.signal``."""
    streamer = _dig(data, "streamer.streamer")
    if not isinstance(streamer, dict):
        return None
    signal = _as_bool(_dig(streamer, "hdmi.signal"))
    if signal is not None:
        return signal
    return _as_bool(_dig(streamer, "source.online"))


def _no_signal(streamer: dict[str, Any]) -> bool:
    """Return True when the streamer explicitly reports no HDMI input signal.

    Firmware V1.10.x keeps ``source.online: true`` and a default
    ``source.resolution`` while ``real_resolution`` is ``"no_signal"`` and
    ``hdmi.signal`` is false, so ``source.online`` alone is not trustworthy.
    """
    if _as_bool(_dig(streamer, "hdmi.signal")) is False:
        return True
    real = first_path(streamer, "source.real_resolution", "real_resolution")
    return real == "no_signal"


def source_online(data: dict[str, Any]) -> bool | None:
    """Return whether the capture source is online (``None`` if streamer is down)."""
    streamer = _dig(data, "streamer.streamer")
    if not isinstance(streamer, dict):
        return None
    online = _as_bool(_dig(streamer, "source.online"))
    if online and _no_signal(streamer):
        return False
    return online


def hdmi_out_signal(data: dict[str, Any]) -> bool | None:
    """Return whether the HDMI output signal is present."""
    streamer = _dig(data, "streamer.streamer")
    if not isinstance(streamer, dict):
        return None
    return _as_bool(_dig(streamer, "hdmi.out_signal"))


def video_resolution(data: dict[str, Any]) -> str | None:
    """Return the current capture resolution as ``"{width}x{height}"``."""
    streamer = _dig(data, "streamer.streamer")
    if not isinstance(streamer, dict) or _no_signal(streamer):
        return None
    width = _as_int(_dig(streamer, "source.resolution.width"))
    height = _as_int(_dig(streamer, "source.resolution.height"))
    if width and height:
        return f"{width}x{height}"
    real = first_path(streamer, "real_resolution", "source.real_resolution")
    if isinstance(real, str) and real:
        return real.split("@")[0] or None
    return None


def video_fps_target(data: dict[str, Any]) -> int | None:
    """Return the configured target FPS (``streamer.params.desired_fps``)."""
    return _as_int(_dig(data, "streamer.params.desired_fps"))


# --- HID --------------------------------------------------------------------


def keyboard_online(data: dict[str, Any]) -> bool | None:
    """Return whether the emulated keyboard is online."""
    return _as_bool(_dig(data, "hid.keyboard.online"))


def mouse_online(data: dict[str, Any]) -> bool | None:
    """Return whether the emulated mouse is online."""
    return _as_bool(_dig(data, "hid.mouse.online"))


def hid_online(data: dict[str, Any]) -> bool | None:
    """Return whether the HID subsystem overall is online."""
    return _as_bool(_dig(data, "hid.online"))


def hid_connected(data: dict[str, Any]) -> bool | None:
    """Return whether the HID USB gadget is connected to the host."""
    return _as_bool(_dig(data, "hid.connected"))


def jiggler_enabled(data: dict[str, Any]) -> bool | None:
    """Return whether the jiggler feature is available (kvmd ``enabled``).

    Not whether it is switched on: that is ``jiggler_on`` (kvmd ``active``).

    ``hid.jiggler`` is normally a dict with an ``enabled`` key, but a bare
    bool is also accepted for robustness across firmware variants.
    """
    jiggler = _dig(data, "hid.jiggler")
    if isinstance(jiggler, bool):
        return jiggler
    if isinstance(jiggler, dict):
        return _as_bool(jiggler.get("enabled"))
    return None


def jiggler_on(data: dict[str, Any]) -> bool | None:
    """Return whether the mouse jiggler is switched on.

    kvmd reports ``{"enabled": <feature available>, "active": <switched on>}``
    and ``POST /api/hid/set_params?jiggler=`` toggles ``active`` (only while
    ``enabled``), so the switch state is ``active``, not ``enabled``. A bare
    bool is accepted for robustness across firmware variants.
    """
    jiggler = _dig(data, "hid.jiggler")
    if isinstance(jiggler, bool):
        return jiggler
    if isinstance(jiggler, dict):
        return _as_bool(jiggler.get("active"))
    return None


def jiggler_active(data: dict[str, Any]) -> bool | None:
    """Return kvmd's ``jiggler.active`` (the jiggler is switched on)."""
    jiggler = _dig(data, "hid.jiggler")
    if not isinstance(jiggler, dict):
        return None
    return _as_bool(jiggler.get("active"))


def jiggler_interval(data: dict[str, Any]) -> int | None:
    """Return the jiggler's configured interval, in seconds."""
    jiggler = _dig(data, "hid.jiggler")
    if not isinstance(jiggler, dict):
        return None
    return _as_int(jiggler.get("interval"))


# --- MSD (mass storage device) ----------------------------------------------


def msd_enabled(data: dict[str, Any]) -> bool | None:
    """Return whether the virtual mass-storage device is enabled."""
    return _as_bool(_dig(data, "msd.enabled"))


def msd_online(data: dict[str, Any]) -> bool | None:
    """Return whether the MSD subsystem is online."""
    return _as_bool(_dig(data, "msd.online"))


def msd_busy(data: dict[str, Any]) -> bool | None:
    """Return whether the MSD subsystem is currently busy."""
    return _as_bool(_dig(data, "msd.busy"))


def msd_connected(data: dict[str, Any]) -> bool | None:
    """Return whether the virtual drive is connected to the target host."""
    value = first_path(data, "msd.drive.connected", "msd.connected")
    return _as_bool(value)


def msd_image(data: dict[str, Any]) -> str | None:
    """Return the name of the currently mounted image, if any.

    ``msd.drive.image`` has been observed as ``null`` when nothing is
    mounted; a plain string or a dict carrying a ``name`` key are both
    handled defensively in case a firmware variant nests it differently.
    """
    value = _dig(data, "msd.drive.image")
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict):
        return _as_str(value.get("name"))
    return None


def msd_cdrom(data: dict[str, Any]) -> bool | None:
    """Return whether the mounted image is exposed as a CD-ROM."""
    return _as_bool(_dig(data, "msd.drive.cdrom"))


def msd_rw(data: dict[str, Any]) -> bool | None:
    """Return whether the mounted image is exposed read-write."""
    return _as_bool(_dig(data, "msd.drive.rw"))


def msd_images(data: dict[str, Any]) -> list[str]:
    """Return the sorted names of images available in storage."""
    images = _dig(data, "msd.storage.images")
    if not isinstance(images, dict):
        return []
    return sorted(images.keys())


# --- System -------------------------------------------------------------


def kvmd_version(data: dict[str, Any]) -> str | None:
    """Return the kvmd fork version string (e.g. ``"4.82"``)."""
    return _as_str(_dig(data, "info.system.kvmd.version"))


def hostname(data: dict[str, Any]) -> str | None:
    """Return the device's configured hostname."""
    value = _dig(data, "glinet.hostname")
    if isinstance(value, dict):
        return _as_str(value.get("hostname"))
    if isinstance(value, str):
        return value or None
    return None


def ip_address(data: dict[str, Any]) -> str | None:
    """Return the device's current IP address."""
    value = first_path(
        data, "glinet.network.config.ip_address", "glinet.network.ip_address"
    )
    return _as_str(value)


def gateway(data: dict[str, Any]) -> str | None:
    """Return the network gateway address."""
    return _as_str(
        first_path(data, "glinet.network.config.gateway", "glinet.network.gateway")
    )


def dhcp_mode(data: dict[str, Any]) -> str | None:
    """Return ``"DHCP"``/``"Static"`` from ``is_dhcp`` (None when unknown)."""
    value = is_dhcp(data)
    if value is None:
        return None
    return "DHCP" if value else "Static"


def captured_fps(data: dict[str, Any]) -> int | None:
    """Return the captured video FPS (None when the streamer is down)."""
    streamer = _dig(data, "streamer.streamer")
    if not isinstance(streamer, dict):
        return None
    return _as_int(_dig(streamer, "source.captured_fps"))


def network_state(data: dict[str, Any]) -> str | None:
    """Return the network link state (e.g. ``"online"``)."""
    return _as_str(_dig(data, "glinet.network.config.state"))


def is_dhcp(data: dict[str, Any]) -> bool | None:
    """Return whether the network interface is configured via DHCP."""
    return _as_bool(_dig(data, "glinet.network.config.is_dhcp"))


# --- Firmware -------------------------------------------------------------


def firmware_latest_version(data: dict[str, Any]) -> str | None:
    """Return the latest firmware version known to the device (server-side)."""
    server = _as_str(_dig(data, "glinet.upgrade_compare.server_version"))
    if server is not None:
        return server
    return firmware_version(data)


def firmware_update_available(data: dict[str, Any]) -> bool | None:
    """Return whether a firmware update is available (server != local version)."""
    compare = _dig(data, "glinet.upgrade_compare")
    if not isinstance(compare, dict):
        return None
    local = _as_str(compare.get("local_version"))
    server = _as_str(compare.get("server_version"))
    if local is None or server is None:
        return None
    return server != local


def firmware_beta_version(data: dict[str, Any]) -> str | None:
    """Return the available beta firmware version, if any."""
    return _as_str(_dig(data, "glinet.upgrade_compare.beta_version"))


def firmware_release_notes(data: dict[str, Any]) -> str | None:
    """Return the release notes, whitespace-collapsed and capped at 255 chars.

    255 matches Home Assistant's ``update`` entity ``release_summary`` limit.
    """
    value = _dig(data, "glinet.upgrade_compare.release_note")
    if not isinstance(value, str) or not value:
        return None
    collapsed = " ".join(value.split())
    return collapsed[:255] or None


def firmware_compare_error(data: dict[str, Any]) -> str | None:
    """Return the error reported by the last upgrade-compare check, if any."""
    return _as_str(_dig(data, "glinet.upgrade_compare.error"))


# --- GPIO ---------------------------------------------------------------


def gpio_channel(data: dict[str, Any], kind: str, channel: str) -> dict[str, Any]:
    """Return the live state dict for one GPIO channel (``{}`` on miss)."""
    value = _dig(data, f"gpio.{kind}.{channel}")
    return value if isinstance(value, dict) else {}


def gpio_model_channels(data: dict[str, Any], kind: str) -> dict[str, Any]:
    """Return the ``gpio_model.<kind>`` channel-definition dict (``{}`` on miss)."""
    value = _dig(data, f"gpio_model.{kind}")
    return value if isinstance(value, dict) else {}


def gpio_state(data: dict[str, Any], kind: str, channel: str) -> bool | None:
    """Return a GPIO channel's live ``state``, coerced to a real bool.

    ``None`` for a missing channel or a non-bool ``state`` value.
    """
    return _as_bool(gpio_channel(data, kind, channel).get("state"))


def gpio_pulse_capable(config: Any) -> bool:
    """Return whether a channel's ``pulse`` config supports a pulse button.

    ``config`` is the value of a channel's ``pulse`` key in ``gpio_model``.
    Upstream kvmd always emits ``pulse: {delay, min_delay, max_delay}`` on
    outputs, so an empty or ``delay``-less dict is malformed, not a real
    "pulse enabled" config -- not capable. Its UI treats ``max_delay == 0``
    as "pulse disabled" for that channel. A missing/``None`` ``max_delay``
    is treated as capable (older firmware may omit it); an explicit
    non-positive or non-numeric ``max_delay`` disables the button.
    """
    if not isinstance(config, dict):
        return False
    delay = config.get("delay")
    if isinstance(delay, bool) or not isinstance(delay, (int, float)):
        return False
    max_delay = config.get("max_delay")
    if max_delay is None:
        return True
    if isinstance(max_delay, bool) or not isinstance(max_delay, (int, float)):
        return False
    return max_delay > 0


def gpio_pulse_delay(config: Any) -> float:
    """Return the configured pulse delay in seconds (``0.0`` on missing/malformed)."""
    if not isinstance(config, dict):
        return 0.0
    delay = config.get("delay", 0)
    if isinstance(delay, bool) or not isinstance(delay, (int, float)):
        return 0.0
    return float(delay)


def gpio_display_name(channel: str, labels: dict[str, Any] | None) -> str:
    """Return the user-facing label for a GPIO channel.

    Prefers ``labels[channel]``; falls back to the channel id
    title-cased with underscores turned to spaces (e.g. ``out_switch`` ->
    ``"Out Switch"``).
    """
    if isinstance(labels, dict):
        label = _as_str(labels.get(channel))
        if label is not None:
            return label
    return channel.replace("_", " ").title()


def _number(value: Any) -> float | int | None:
    """Return ``value`` if it's a real number (bools rejected), else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


# Small bounded caches keyed on id() of the raw ``switch_model.ports`` list;
# the list itself is stored and compared with ``is`` so a recycled id() can
# never alias. Several Comet X entries therefore don't thrash a single slot.
_CACHE_MAX = 8
_ports_cache: dict[int, tuple[list[Any], list[dict[str, Any]]]] = {}
_options_cache: dict[int, tuple[list[Any], dict[str, str]]] = {}


def _cache_put(cache: dict[int, Any], ports: list[Any], result: Any) -> None:
    if len(cache) >= _CACHE_MAX:
        cache.pop(next(iter(cache)))
    cache[id(ports)] = (ports, result)


def switch_ports(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the switch model's port dicts that have a str ``id`` and int ``channel``."""
    ports = _dig(data, "switch_model.ports")
    if not isinstance(ports, list):
        return []
    hit = _ports_cache.get(id(ports))
    if hit is not None and hit[0] is ports:
        return hit[1]
    result = _filter_ports(ports)
    _cache_put(_ports_cache, ports, result)
    return result


def _filter_ports(ports: list[Any]) -> list[dict[str, Any]]:
    return [
        p
        for p in ports
        if isinstance(p, dict)
        and isinstance(p.get("id"), str)
        and isinstance(p.get("channel"), int)
        and not isinstance(p.get("channel"), bool)
    ]


def switch_port(data: dict[str, Any], port_id: str) -> dict[str, Any] | None:
    """Return the port dict with ``id == port_id`` (``None`` on miss)."""
    for port in switch_ports(data):
        if port["id"] == port_id:
            return port
    return None


def switch_port_name(port: dict[str, Any]) -> str:
    """Return a port's user name, or ``"Port N"`` (1-based channel) when blank."""
    name = _as_str(port.get("name"))
    if name is not None:
        name = name.strip()
    return name or f"Port {port['channel'] + 1}"


def switch_port_options(data: dict[str, Any]) -> dict[str, str]:
    """Return ``{display_name: port_id}``; duplicate names get ``"name (id)"``."""
    raw = _dig(data, "switch_model.ports")
    if isinstance(raw, list):
        hit = _options_cache.get(id(raw))
        if hit is not None and hit[0] is raw:
            return hit[1]
    ports = switch_ports(data)
    names = [switch_port_name(p) for p in ports]
    counts = Counter(names)
    result = {
        (f"{name} ({p['id']})" if counts[name] > 1 else name): p["id"]
        for p, name in zip(ports, names)
    }
    if isinstance(raw, list):
        _cache_put(_options_cache, raw, result)
    return result


def switch_active_port_id(data: dict[str, Any]) -> str | None:
    """Return ``switch.summary.active_id`` when it's a non-empty string."""
    return _as_str(_dig(data, "switch.summary.active_id"))


def switch_link(data: dict[str, Any], kind: str, index: int) -> bool | None:
    """Return ``switch.<kind>.links[index]`` (``kind``: ``video``/``usb_otg``) or ``None``."""
    value = _dig(data, f"switch.{kind}.links.{index}")
    return value if isinstance(value, bool) else None


def switch_atx_led(data: dict[str, Any], led: str, index: int) -> bool | None:
    """Return ``switch.atx.leds.<led>[index]`` (``power``/``hdd``) or ``None``."""
    value = _dig(data, f"switch.atx.leds.{led}.{index}")
    return value if isinstance(value, bool) else None


def health_cpu_percent(data: dict[str, Any]) -> float | int | None:
    """Return ``info.health.cpu.percent``."""
    return _number(_dig(data, "info.health.cpu.percent"))


def health_mem_percent(data: dict[str, Any]) -> float | int | None:
    """Return ``info.health.mem.percent``."""
    return _number(_dig(data, "info.health.mem.percent"))


def health_cpu_temp(data: dict[str, Any]) -> float | int | None:
    """Return ``info.health.temp.cpu`` in degrees C."""
    return _number(_dig(data, "info.health.temp.cpu"))


def health_net_rx_rate(data: dict[str, Any]) -> float | int | None:
    """Return ``info.health.net.rx_rate`` in bytes/s."""
    return _number(_dig(data, "info.health.net.rx_rate"))


def health_net_tx_rate(data: dict[str, Any]) -> float | int | None:
    """Return ``info.health.net.tx_rate`` in bytes/s."""
    return _number(_dig(data, "info.health.net.tx_rate"))


def mouse_outputs_available(data: dict[str, Any]) -> list[str]:
    """Return ``hid.mouse.outputs.available`` filtered to non-empty strings."""
    avail = _dig(data, "hid.mouse.outputs.available")
    if not isinstance(avail, list):
        return []
    return [o for o in avail if isinstance(o, str) and o]


def mouse_output_active(data: dict[str, Any]) -> str | None:
    """Return ``hid.mouse.outputs.active`` when it's a non-empty string."""
    return _as_str(_dig(data, "hid.mouse.outputs.active"))
