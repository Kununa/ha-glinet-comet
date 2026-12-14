# ha-glinet-comet

Home Assistant custom integration for the GL.iNet Comet PoE KVM (GL-RM1PE),
which runs `glkvm` — GL.iNet's fork of PiKVM's `kvmd`.

## Architecture

- `api.py`: HTTP + WebSocket client. `coordinator.py`:
  `CometDataUpdateCoordinator` combines a WebSocket push tier (fast state)
  with a slow HTTP-poll tier (`update_interval`, default 300s via
  `CONF_SCAN_INTERVAL`) for reads the socket doesn't carry (hostname,
  network, firmware/upgrade info; `atx` is also polled here — see Gotchas).
- Setup: `__init__.py` stores `CometRuntimeData(coordinator, client)`
  (defined in `data.py`) on `entry.runtime_data`; platforms read it from
  there. HID services are registered once in `async_setup` (`services.py`).
- State schema (`coordinator._state`): `atx`, `hid`, `msd`, `streamer`,
  `gpio`, `gpio_model`, `gpio_labels`, `switch`, `switch_model` (replaced
  wholesale on a model frame, like `gpio_model`), `info` (incl.
  `info.health`), `glinet` (hostname/network/
  upgrade_*), `unsupported` (fields the firmware 400'd on, skipped on later
  cycles), `ws_connected`.
- WS-pushed state is applied via `self.data = dict(self._state)` +
  `self.async_update_listeners()` (`_push_state`) — **not**
  `async_set_updated_data`, which reschedules `update_interval` on every
  call and would starve the slow HTTP tier if called per WS frame.
- Soft-core failure tier: a per-subsystem `CometApiError` (any status,
  including 400/404) on a CORE read (`atx`, `info_system`, `hid`, `msd`,
  `streamer`) keeps that subsystem's last state, logs warn-once/then-debug
  (`_log_read_failure`, tracked via `_read_warned`), and the cycle still
  succeeds — core reads are never added to `unsupported` (that means "skip
  forever"). Exceptions: if ALL core reads fail in the same cycle, or this
  is the first-ever cycle (`_had_successful_cycle` still `False` —
  `CometEntity.__init__` snapshots device serial/model/sw_version from that
  first cycle), the cycle raises `UpdateFailed` instead. Auth/rate-limit/
  connection errors and optional-read 400/404-vs-retry rules are unchanged.
- Subsystem merges are deep-merges (`_deep_merge`), never wholesale
  replacement, except `msd.storage` (a merge could never notice a removed
  image) and `gpio`/`gpio_model` on a full `GET /api/gpio`.
- GPIO entities (v0.2.0, dynamic since v0.2.1): one `binary_sensor` per
  input channel, plus a `switch` per output channel whose model has
  `switch: true` or a `button` per output channel with a `pulse` config
  (`max_delay` missing/`None` or `> 0`; explicit `max_delay: 0` means
  "pulse disabled" per upstream kvmd) and no switch capability. Only
  which entity kind a channel gets (switch vs. pulse button vs. skipped)
  is decided once, at setup; a channel's label and, for a pulse button,
  its `delay` are read live from `coordinator.data` on every access/press
  (falling back to a title-cased channel id for the label), so a relabel
  or a changed delay reaches the entity without a reload. Entities are
  unavailable unless the channel reports `online: true`. No optimistic
  update — the device pushes `gpio` WS frames. `api.py` gained
  `gpio_switch(channel, state)` / `gpio_pulse(channel, delay)`;
  `parsers.py` gained `atx_hdd_active`,
  `gpio_channel`, `gpio_model_channels`, `gpio_display_name`. `gpio` is
  polled every slow cycle, same as `atx` (see Gotchas); each platform adds
  new channels dynamically via `gpio.py`'s `async_setup_gpio_entities`,
  guarded by a `gpio_model` object-identity check plus a per-channel
  dedupe set. A channel that vanishes from a later `gpio_model` is never
  removed — its entity is just left unavailable.

- Entity names/icons live in `strings.json` + `translations/en.json` (kept
  identical) under `entity.<platform>.<translation_key>` and `icons.json`;
  static entities use `translation_key`, never hard-coded `name=`/`icon=`
  (GPIO entities and per-port Comet X entities keep a live `name`). Test
  enforces key coverage.
- `PARALLEL_UPDATES`: 0 for read-only platforms (binary_sensor, sensor,
  camera, update), 1 for button/switch/select.
- WS reconnect backs off exponentially from `ws_reconnect_delay` (cap 300s;
  the counter resets only after a connection survived `_WS_STABLE_SECONDS`,
  not on the handshake); WARNING only on the first consecutive failure.
- `info_system`/`upgrade_version`/`upgrade_compare` are gated by
  `SLOW_READ_INTERVAL` (`_slow_last`; WS reconnect resets all but compare).
  `hostname`/`network` stay on every slow cycle so IP changes show promptly.
- Added: `ws_connected` binary_sensor; `captured_fps` sensor; disabled-by-
  default diagnostic `mac_address`/`gateway`/`dhcp` sensors.

## Auth

- `POST /api/auth/login` once, form-encoded: `user`, `passwd`, `expire=0`.
  When `totp_secret` is configured, `passwd = password +
  pyotp.TOTP(secret).now()` (appended, no separator, fresh every call).
  Token read from `result.token` (top-level `token` also checked).
  Self-signed cert: aiohttp `ssl=False` unless `verify_ssl` is set.
- Authenticated HTTP requests send header `Token: <token>`. WebSocket:
  `wss://<host>/api/ws?stream=<0|1>&auth_token=<token>` — `stream=0` is the
  default (video off; `keep_video_active` option turns on `stream=1`), since
  kvmd only keeps its video pipeline running while a `stream=1` client is
  connected. HDMI/resolution/fps sensors and camera snapshot need it on.
  **Verified 2026-10-24:** `stream=1` alone suffices on the Comet X
  (pipeline up in ~2s, idles ~10s after close) but **not on the Comet PoE**
  (fw V1.10.1): `hdmi.signal`/`source.online` stay false and snapshots 503
  until a real WebRTC viewer is connected. Mechanism (v0.5.0,
  `video_session.py`): ICE + DTLS handshake via `aioice`/pyOpenSSL (SRTP
  is dropped unread, nothing decoded; ~1.5 Mbps, ~3% of a core, wake <1s;
  aiortc rejected because HA pins `av==19`), signalled over
  `wss://<host>/lws/ws?auth_token=` (`connect_lws()`, heartbeat off). Protocol:
  send `{"type":"create","orientation":0}` → server `{"type":"id","id":sid}`
  → send `offer` (plain SDP, recvonly H264 pt 102, candidates inline) + one
  `ice` per candidate (`candidate:` prefix, sdpMid "0", mline 0) → server
  `answer`/`ice`; app-level `{"event_type":"ping","event":{}}` every 2s
  (`pong` replies). **Every message after `id` must carry `id`.** After the
  answer (+0.5s) `add_remote_candidate(None)`, ICE connect, DTLS (accept if
  remote setup is `active`, else connect), then only DTLS records (first byte
  20-63) are fed to SSL.
  Capture is up ~3s after connect, down ~3-5s after close. The Comet X returns
  502 on `/lws/ws` (404 also treated alike) → `CometUnsupportedError` →
  manager marks itself unsupported, one WARNING. Two modes: camera
  `async_camera_image` calls `video.wake()` (15s hold) when the snapshot
  fails and `source_online` is not true; with `keep_video_active`,
  `_continuous_loop` holds a session continuously if still offline 10s after
  the WS connects (backoff 10s→300s). Deps are imported lazily via
  executor (`_load_deps`). Remaining limitation: a Comet X with HDMI
  unplugged looks "offline" and may start a session needlessly, which then
  502s → unsupported (logged once).
- On `401`/`403` (HTTP or WS handshake), re-login **once** and retry; a
  second failure raises `CometAuthError` → `ConfigEntryAuthFailed` (HA
  reauth). `429` raises `CometRateLimitError(remaining_time)` →
  `UpdateFailed`; the WS loop sleeps `remaining_time` before reconnecting.
- **Never loop on login failure.** The device locks logins for 10 minutes
  after 10 failures, every extra attempt counts toward that —
  `async_login()` and `tools/dump_api.py`'s `login()` are single-shot by
  design; don't add a retry loop around either.
- Login-generation guard: `_reauth` captures `_login_gen` before taking
  `_login_lock`; if it changed while waiting, reuse the new token or
  re-raise `_last_login_error` instead of POSTing another login; a
  caller whose 401 arrives *after* a login already failed for the same
  stale token re-raises too, within `LOGIN_FAILURE_SHARE_WINDOW` (30s).
  Net: one burst of 401s = one login attempt against the lockout counter.
- Boot-time rejection (v0.7.1): `CometApiClient.login_rejections` counts
  consecutive login POSTs rejected 401/403 (reset on success; invalid TOTP
  secret, two-step and connection errors don't count). `hold_login(s)` makes
  `_reauth` re-raise `_last_login_error` without POSTing, for every caller,
  until expiry/success; explicit `async_login()` ignores it. Coordinator
  `_was_offline` (set when an established WS drops, cleared on WS connect):
  if set and `login_rejections == 1`, `_defer_auth_error()` arms the hold once
  per rejection (`login_gen`) for `AUTH_RETRY_DELAY` (120s, `const.py`) and
  returns the wait; poll raises `UpdateFailed`, `_ws_loop` warns, sleeps
  wait+1s and retries. A second rejection (or no prior offline) -> reauth as
  before. Max 2 login POSTs in total.
- `.comet_pass` (dev tool only, gitignored) values may be wrapped in one
  matching pair of quotes (`user: "admin"`); `_unquote()` strips exactly
  one such pair, no more.

## Gotchas learned

- Video tests need `aioice`/`pyOpenSSL`/`cryptography` in `requirements-dev.txt`.
  hassfest rejects HA-core deps (e.g. `pyOpenSSL`) in `manifest.json` requirements.
- Python 3.14 (HA 2026.11 needs >=3.14.2); `.python-version` pins it.
- pyotp 2.12.0–2.12.4 raise `ValueError` for TOTP secrets under 112 bits;
  2.12.5+ only emits `InsecureSecretWarning`. Valid test secrets must be 32
  base32 chars (real Comet secrets are); invalid-secret tests use malformed
  base32 (`"!!notbase32!!"`), which raises on every version. A bad secret is
  `invalid_totp` in the config flow and `CometAuthError` (→ reauth, no POST)
  in `api.py`.
- `CometApiError.status` (HTTP status; `200` for an `ok:false` envelope;
  `None` for an unparseable body) is what the coordinator uses to decide
  whether an optional read is unsupported: only `400`/`404` mark a field
  `unsupported` (skipped thereafter), any other status just retries next
  cycle.
- `info?fields=hw` 400s everywhere seen (no longer read); `info?fields=health` 400s on
  V1.9.1 but is 200 on V1.10.1 (both models; `fan` also 400). It's an
  optional read: health sensors are skipped when `health` is in
  `unsupported`, and WS `info.health` merges into `info.health`.
- `GET /api/switch` (+ WS `switch`, partial deltas) is 200 on Comet X,
  404 on the PoE (V1.10.1 release2) → `unsupported`, no port entities.
  Port entities/selects are added dynamically via `switch_ports.py`
  (object-identity guard on `switch_model`, per-port dedupe, never removed).
  `custom_screen/status` is 200 on the X only. `switch/set_active` is verified (see Comet X section); other writes
  (`switch/atx/click`) and `hid/set_params?mouse_output`
  are unverified live; never use `switch/reset` (reboots the unit).
- `streamer.streamer` can be `null` and the snapshot endpoint can 503 when
  no one has an active video viewer — always null-check / JPEG-magic-check
  (`\xff\xd8`, see `get_snapshot`) rather than assuming a shape.
- No `atx` WebSocket event was ever observed (0/2 live captures), unlike
  other absent/disabled features (`fingerbot`, `ocr`) which still pushed a
  status once — hence `atx` is polled on the slow HTTP tier as a fallback
  instead of relying on WS push alone.
- ATX write routes (`atx/click`, `atx/power`) return HTTP 500 with a
  plain-text body (not the usual JSON envelope) when no ATX board is
  attached — handled as a generic `CometApiError`, not JSON-parsed.
- `/api/upgrade/reboot` and `/api/upgrade/reset_default` are **GET**
  handlers in glkvm that execute for real on GET, with no method gating.
  Never probe them; `tools/dump_api.py` hard-refuses them via
  `NEVER_TOUCH` regardless of flags. `api.py`'s `reboot()` uses GET
  deliberately (POST 405s there) — it's only ever invoked by the user
  pressing the Reboot button.
- On serial-less firmware, `_unique_id_from_info` falls back to `host` as
  the unique id — so `config_flow.py`'s reconfigure step migrates that id
  when the host changes (comparing the entry's pre-update `unique_id` to
  its pre-update `host`, since a host-derived id was never a real device
  identity) instead of aborting with `unique_id_mismatch`. The same branch
  also fires when the new host turns out to be a genuinely different device
  that reports a serial — a host-fallback entry then migrates straight to
  that device's serial-derived id; accepted for the same reason, since a
  host-derived id never carried real device identity in the first place.
  Deliberately skips `_abort_if_unique_id_configured` on that path —
  pointing a host-fallback entry at an already-configured serial is an
  accepted, unhandled edge case.

- Availability: `CometEntity.available` is also True while
  `data["ws_connected"]` is set (`_ws_backed = True`), so a failed slow poll
  doesn't blank WS-fed entities; poll-only entities (update, glinet.*
  sensors) set `_ws_backed = False`. `device_info` is a live property.
- Optimistic updates use `coordinator.push_partial(subsystem, patch)`
  (deep-merge + `_push_state`), never `async_set_updated_data`.
- WS frames that fail to parse / aren't dicts are skipped (debug log), not a reconnect.

## Conventions

- Commit messages are plain, imperative, present-tense summaries ("Add X", "Fix Y").
- Dev tooling via `uv` (`uv venv`, `uv run pytest -q`,
  `uv run python tools/dump_api.py`).
- `api.py` is a clean-room implementation against the documented kvmd-style
  contract (endpoints/shapes only) — no code copied from GL.iNet's GPL
  `glkvm`/`glkvm-comet` sources; this integration itself ships under MIT.
- Tests run offline against fixtures/stubs in `tests/` (no device, no real
  Home Assistant). CI's `import-smoke` job is the only place platform
  modules are imported against a real `homeassistant` package.

## Release process

Bump `manifest.json`'s `version` in the commit that ships the release, then
either run the Release workflow by hand with the tag as input
(`gh workflow run release.yml -f tag=vX.Y.Z`; it creates the tag and the
GitHub release on `main`) or cut the release in the UI. Either way
`release.yml` refuses a tag that doesn't match the manifest version and
attaches `custom_components/glinet_comet` zipped as `glinet_comet.zip`.

## Verified shapes (live, 2026-08-29, fw V1.9.1 release1)

Device: model `RM1PE`, kvmd fork `4.82`, kernel `aarch64`/`6.1.141`,
platform base "Rockchip RV1126B-P EVB V14 Board" (`board=rpi4`,
`type=rpi`). 2FA is enabled. ATX board **not attached** —
`atx.enabled: false` is correct/expected on this unit.

Reads (`GET /api/<path>`, shapes below unwrapped from
`{"ok":bool,"result":{...}}`):

- `atx` [200]: `{"busy":false,"enabled":false,"leds":{"hdd":false,"power":false},"power":"off"}`
- `hid` [200]: `{"busy":false,"connected":true,"enabled":true,"jiggler":{"active":false,...},"keyboard":{"leds":{...},"online":true,...},"mouse":{"absolute":true,"online":false,...},"online":true}` — `hid.connected` exists (top-level bool).
- `msd` [200]: `{"available_devices":{...},"drive":{"cdrom":true,"connected":false,"image":null,"rw":false},"drive_partition":{...},"enabled":true,"online":false,"storage":{"images":{},"parts":{...}}}` — `connected` lives at `msd.drive.connected`; `images` at `msd.storage.images` (empty here).
- `streamer` [200]: `{"features":{...},"limits":{...},"params":{"desired_fps":40,"h264_bitrate":2000-20000,"h264_gop":30-60,"quality":80,"venc_mode":"normal"|"smart",...},"streamer":{...}|null}` — **`streamer.streamer` is sometimes `null`** (seen when the streamer/snapshot was 503ing — see Snapshot below); consumers must null-check it. When populated (a separate run): `streamer.streamer.hdmi:{"out_signal":false,"signal":true}`, `.source:{"captured_fps":60,"online":true,"real_resolution":"1920x1080@60","resolution":{"height":1080,"width":1920}}` — both `source.online`/`.resolution` confirmed to exist when the subsystem is up. `params` also changed between runs (2000/30/normal vs 20000/60/smart) — it's live, mutable state, not static config.
- `gpio` [200]: `{"model":{"scheme":{"inputs":{},"outputs":{}},"view":{"header":{...},"table":[]}},"state":{"inputs":{},"outputs":{}}}` — no GPIO channels configured on this unit.
- `info?fields=system,auth,meta,extras` [200]: sections confirmed `auth`,`extras`,`meta`,`system` (all present as one combined GET). `info?fields=hw` → **400** `ValidatorError`, "Failed sub-validator on one of the item of ['hw']" — upstream kvmd's legacy `hw` field is **also invalid** on this fork, same as `health`. **No CPU/mem/temp/network health metrics are exposed via `/api/info` on this firmware at all** (neither `health` nor `hw`); superseded: `health` is 200 on V1.10.1 (see Comet X section).
- `system/get_hostname` [200]: `{"hostname":"<redacted>","success":true}` — flat under `result`.
- `system/get_network_config` [200]: `{"config":{"dns_servers":["<redacted>","..."],"gateway":"<redacted>","interface":"eth0","ip_address":"<redacted>","is_dhcp":true,"mac_address":"<redacted>","state":"online"},"success":true}`.
- `system/get_param` [200]: `{"absolute_mouse":true,"cdrom_vendor":"Glinet","otg_manufacturer":"Glinet","otg_serial":"<redacted>","privacy_enable":false,"success":true}` — static hardware/OTG descriptors, not live state.
- `upgrade/version` [200]: `{"model":"RM1PE","version":"V1.9.1 release1"}`.
- `upgrade/compare` [200]: `{"local_model":"RM1PE","local_version":"...","server_model":"RM1PE","server_version":"...","release_note":"## New Features…","beta_version":"","error":null}`.
- `custom_screen/status` → 400 `BadRequestError`, "Failed to get custom screen status: Command […] exit status 4" — no OLED screen on this unit.
- `auth/check` [200]: `{}` (200 alone confirms the token).
- `2fa/is_enabled` [200]: `{"enabled":true}`.

WS events seen in 30s, first frame was `loop`:

- `loop` (×1): `{"version":{"major":4,"minor":82}}`.
- `info` (×4, **one section per frame** — merge, don't expect one shot): `auth` (`{"enabled":true}`), `meta` (`{"kvm":{},"server":{"host":"<redacted>"}}`), `system` (`kernel`, `kvmd.version`, `platform.{base,board,model,serial,type,video}` — **`serial` exists**, redacted — `streamer`), `extras` (per-daemon list: ipmi/janus/media/pion/vnc/webrtc, each `{enabled,started,...}`). No `health` section appeared on V1.9.1, matching the GET 400 (V1.10.1 does push it).
- `hid`, `msd`, `gpio`, `streamer` (×1+ each): **identical shape to their GET counterpart** (the unwrapped `result`), including `streamer.streamer` also arriving `null` in the same run the GET showed it `null`. One run saw `hid` fire twice with `mouse.online` flipping `true`→`false` between frames — live confirmation the push events reflect real state changes.
- `hid_keymaps` (×1): `{"keymaps":{"available":["ar","bepo","...34 layouts"],"default":"en-us"}}`.
- `ocr` (×1): `{"enabled":false,"engine":"tesseract","langs":{"available":[],"default":[]}}`.
- `recorder` (×1): `{"elapsed_seconds":0,"file":"","recording":false}`.
- `fingerbot` (×1): `{"exist":false}`.
- **No `atx` event fired in 30s, confirmed across two separate runs.** Unlike `fingerbot`/`ocr` (absent/disabled features that still pushed a status once), ATX pushed nothing — needs a longer capture or an ATX state change to confirm if/when it ever does.

## Verified shapes: Comet X (GL-RM4PE, live 2026-10-24, fw V1.10.1 release4)

Existing reads match the RM1PE shapes. New:

- `switch`: `model.ports[] {id:"1.1".."1.4", channel:0-3, name:"", atx.click_delays}`, `summary {active_id, active_port, synced}`, `video.links[4]`, `usb_otg.links[4]`, `atx {busy[], leds{power[], hdd[]}}` (per-port arrays, empty without a GL-ATXPC board); other keys (`beacons/colors/edids/units`) ignored.
- `info.health`: `cpu.percent`, `mem.percent`, `temp.cpu`, `net.rx_rate/tx_rate`, `throttling`.
- `hid.mouse.outputs {active:"usb", available:[usb,usb_rel,usb_hybrid,usb_touch]}` (also on the PoE).
- Fixture: `tests/fixtures/state_live_rm4pe.json`.
- **Verified 2026-10-25:** `POST switch/set_active?port=<id>` → 200 `{}`;
  `summary.active_id` flips immediately and the single capture pipeline
  follows the active port (no WS reconnect). On a port with no source:
  `hdmi.signal` false, `source.real_resolution` `"no_signal"`, snapshot 503,
  but **`source.online` stays `true`** — so on the X `source_online()` never
  triggers a video wake (the "HDMI unplugged → needless session" limitation
  above doesn't occur in practice). Back to a live port: signal + 200
  snapshot within ~1s.

## Firmware install (v0.7.0; contract from public glkvm source 1.10.0; verified live 2026-12-14, Comet X V1.10.3 → V1.10.5; PoE install untested)

- Observed: WS down ~3 min for flash + reboot. One login was rejected (403)
  during that window although the credentials were fine; valid login was
  accepted again 47s later (cause unconfirmed). Since v0.7.1 a first
  rejection after an offline period waits 120s and retries once (see Auth).

- `GET upgrade/download` -> `{size}` at once, downloads in background (calling
  again restarts it; side-effecting GET, in `NEVER_TOUCH`). `GET
  upgrade/download_info` -> `{size,total_size}`; a failed download only stops
  growing. `POST upgrade/start` flashes (keeps config) and reboots ~1s later;
  failure is HTTP 200 `ok:true` with `status:"Upgrade failed"` (+`message`/
  `stderr`). Never send `skip_verify`/`save_config=false`; release channel only.
- `update.py`: own `_installing` flag (HA resets `_attr_in_progress`). Foreground:
  download + poll (2s; stall 60s -> error; only `CometConnectionError` tolerated
  between polls; `total_size` 0/non-int falls back to `upgrade_download()`'s
  size), then `upgrade_start()`. Only `CometConnectionError` or `CometApiError`
  502/504 from start is "ambiguous" -> proceed; any other error raises and
  clears flags. Background `_watch_task` reads only coordinator state (no client
  calls, no login-lockout risk) until `installed_version` differs from the
  pre-install one (15 min); the WS reconnect refreshes `upgrade_version`.

## Destructive GET routes — never probe

`/api/upgrade/reboot` and `/api/upgrade/reset_default` are registered as
**GET** handlers in glkvm and execute for real on GET — no method gating.
A GET probe of `/api/upgrade/reboot` in an earlier run returned a plain
200 and really did reboot the device (confirmed by source review after
the fact) — the CLAUDE.md note from that run claiming it "did not reboot"
was **wrong**; it was inferred from the WS capture completing right after,
which just means the reboot hadn't taken effect yet at that instant.
`/api/upgrade/start` and `/api/msd/partition_format` are treated the same
way out of caution (registered similarly in glkvm). `tools/dump_api.py`
hard-codes these four as `NEVER_TOUCH` and every GET helper in it refuses
to request them, independent of `--probe-writes` or the `READS`/
`PROBE_PATHS` lists. Do not remove that guard or add these paths back to
any read/probe list without confirming safety from source first.

`--probe-writes` (GET only, never POST) — from the run before the
`upgrade/reboot` incident (`gpio/pulse` is from the later 2026-08-29 run):

| route | status | route | status |
|---|---|---|---|
| `atx/click` | 405 | `hid/print` | 405 |
| `hid/events/send_shortcut` | 405 | `gpio/switch` | 405 |
| `hid/set_params` | 405 | `upgrade/reboot` | **200 — reboots; NEVER_TOUCH, not probed again** |
| `msd/set_connected` | 405 | `gpio/pulse` | 405 |

Snapshot: `GET /api/streamer/snapshot?allow_offline=1` → **200** JPEG
(`ffd8ffe0` magic) in one run; **503** JSON error body in another, at the
same time `streamer.streamer` was `null` — the streamer subsystem isn't
always up; consumers must handle both. Login token was found at
`result.token` (confirmed across both runs).

## Still unverified

- Whether `atx` ever emits a WS event on this hardware (0/2 runs so far).
- `custom_screen/status` with hardware present; `gpio.model.scheme` with real channels (both empty/absent on this unit).
- Actual write behavior of `atx/click`, `hid/*`, `msd/set_connected`, `gpio/switch`/`gpio/pulse` (no GPIO channels configured on this unit; GET-probed only, per the read-only mandate — see NEVER_TOUCH above for why POST-probing isn't done at all).
