"""Command-line entry point for BushDump.

Heavy deps (bleak, httpx) are imported lazily inside command handlers so that
`--help` and the test suite don't require them.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import datetime
import functools
import select
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Iterator
from enum import Enum
from typing import IO, TYPE_CHECKING

import argcomplete

from bushdump import __version__, config, helper, sync

if TYPE_CHECKING:
    from bushdump import health, wifi
    from bushdump.camera import CameraClient

MEDIA_TYPES = ("Photo", "Video")
_MEDIA_TYPE_CODE = {"Photo": 1, "Video": 2}

# Set by cmd_sync before calling into _sync_one/_wake_and_report; reset after.
_log_file: IO[str] | None = None
_verbose: bool = False
# Whether this run actually moved the laptop onto a camera AP. Only then is the
# closing "rejoin your normal network" notice true — a run that bailed on every
# camera never left the network it started on, and saying otherwise sends you
# hunting through WiFi settings for nothing.
_joined_ap: bool = False


def _note_joined_ap() -> None:
    """Record that we are now on a camera's AP, not the network we started on."""
    global _joined_ap
    _joined_ap = True


def _out(msg: str = "", *, err: bool = False) -> None:
    """Print to stdout/stderr and tee to the log file if open."""
    print(msg, file=sys.stderr if err else sys.stdout)
    if _log_file is not None:
        print(msg, file=_log_file)


def _vout(msg: str = "") -> None:
    """Verbose line: always to log file; stdout only if --verbose."""
    if _log_file is not None:
        print(msg, file=_log_file)
    if _verbose:
        print(msg)


def _ansi(text: str, code: str) -> str:
    if sys.stdout.isatty():
        return f"\033[{code}m{text}\033[0m"
    return text


def _warn_line(w: health.Warning) -> None:
    code = "1;33" if w.level == "warn" else "1;31"
    _out(_ansi(f"  ! {w.message}", code), err=True)


def _out_conflicts(conflicts: list[str]) -> None:
    _out("\nWARNING: filename conflict(s) — files were saved under alternate names:", err=True)
    for c in conflicts:
        _out(f"  {c}", err=True)
    _out("Review these in your output directory.", err=True)


def _fmt_eta(s: float) -> str:
    s = int(s)
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}m {sec:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


def _open_log(spec: str | None) -> IO[str] | None:
    """Open a log file from a --log argument value. None → logging disabled."""
    if spec is None:
        return None
    if spec == "auto":
        log_dir = config.CONFIG_DIR / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        path = log_dir / f"sync-{ts}.log"
    else:
        from pathlib import Path

        path = Path(spec).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
    return path.open("w", encoding="utf-8")


def _is_expected_camera_error(exc: Exception) -> bool:
    """True for routine camera/network failures that should not print a traceback."""
    module = type(exc).__module__
    return isinstance(exc, (RuntimeError, FileNotFoundError)) or module.startswith("httpx")


def _handle_expected_camera_errors(
    func: Callable[[argparse.Namespace], int],
) -> Callable[[argparse.Namespace], int]:
    @functools.wraps(func)
    def wrapper(args: argparse.Namespace) -> int:
        try:
            return func(args)
        except Exception as e:
            if not _is_expected_camera_error(e):
                raise
            print(f"Error: {e}", file=sys.stderr)
            return 1

    return wrapper


def _set_camera_clock(client: CameraClient) -> None:
    """Set the camera clock to the current UTC time and report the residual drift.

    Captures `now()` immediately before the set so no answer-delay lag is baked in.
    """
    from bushdump.camera import parse_info4

    client.set_clock(datetime.datetime.now(datetime.UTC))
    ti = parse_info4(client.time_info())
    if ti is not None:
        residual = abs((ti.clock_utc - datetime.datetime.now(datetime.UTC)).total_seconds())
        _out(f"  Clock set. Residual drift: {residual:.0f}s", err=True)
    else:
        _out("  Clock set.", err=True)


def _prompt_clock_sync_with_timeout(
    client: CameraClient, drift_secs: float, timeout: float = 5.0
) -> bool:
    """Offer to sync the camera clock now; auto-No after `timeout` seconds.

    Returns True if the clock was set, False if declined/timed out/cancelled.
    """
    import select

    direction = "behind" if drift_secs < 0 else "ahead"
    prompt = (
        f"  Set camera clock now? (camera {abs(drift_secs):.0f}s {direction}) "
        f"[y/N] (auto-No in {timeout:.0f}s) "
    )
    _out(prompt, err=True)
    try:
        if not sys.stderr.isatty() or not select.select([sys.stdin], [], [], timeout)[0]:
            _out("  (timed out — skipping clock sync)", err=True)
            return False
        answer = sys.stdin.readline().strip().lower()
    except (EOFError, KeyboardInterrupt):
        _out("\n  (cancelled — skipping clock sync)", err=True)
        return False
    if answer != "y":
        return False
    _set_camera_clock(client)
    return True


def _run_health_checks(
    client: CameraClient,
    cam: config.Camera,
    *,
    interactive: bool,
    auto_sync_secs: int = config.DEFAULT_CLOCK_AUTO_SYNC_SECS,
) -> health.Warning | None:
    """Run health checks and print warnings, handling clock drift by band.

    Returns the clock Warning if the clock was left out of sync (the ≥threshold
    prompt was declined or timed out), so the caller can re-warn at the end of the sync.
    Returns None when the clock was synced, within tolerance, or not interactive.
    """
    from bushdump import health

    stats = client.stats()
    time_info = client.parsed_time_info()
    warnings = health.evaluate(
        stats,
        time_info,
        expect_ext_power=cam.expect_ext_power,
    )
    clock_warning = next((w for w in warnings if w.code == "clock_drift"), None)
    for w in warnings:
        if w.code != "clock_drift":
            _warn_line(w)

    if clock_warning is None or time_info is None:
        return None

    if not interactive:
        _warn_line(clock_warning)
        return None

    drift = (time_info.clock_utc - datetime.datetime.now(datetime.UTC)).total_seconds()
    action = health.clock_sync_action(drift, auto_sync_secs)
    if action == "auto":
        direction = "behind" if drift < 0 else "ahead"
        _out(f"  Camera clock was {abs(drift):.0f}s {direction} — synced.", err=True)
        _set_camera_clock(client)
        return None
    if action == "prompt":
        _warn_line(clock_warning)
        if _prompt_clock_sync_with_timeout(client, drift):
            return None
        return clock_warning
    return None


def cmd_cameras(args: argparse.Namespace) -> int:
    cfg = config.load_config()
    if not cfg.cameras:
        print("No cameras configured. Run `bushdump register` (or edit the config).")
        return 0
    meta = config.load_meta()
    for name, cam in cfg.cameras.items():
        print(name)
        ident = meta.get(name, {})
        if ident:
            model_str = " ".join(filter(None, [ident.get("brand"), ident.get("product")]))
            ver = ident.get("ver", "")
            last_seen = ident.get("last_seen", "")
            suffix = f"  (last seen {last_seen})" if last_seen else ""
            print(f"    model:  {model_str}  {ver}{suffix}".rstrip())
        print(f"    ssid:   {cam.ssid or '(unset)'}")
        print(f"    ble:    {cam.ble_address or '(unset)'}")
        print(f"    output: {cam.output_dir}")
    return 0


def _cache_identity(client: CameraClient, cam_name: str) -> None:
    """Fetch /cmd/info/1 and persist it to meta.json. Best-effort — never raises."""
    import datetime as _dt

    try:
        ident = client.identity()
        if not ident:
            return
        meta = config.load_meta()
        meta[cam_name] = {**ident, "last_seen": _dt.date.today().isoformat()}
        config.save_meta(meta)
    except Exception:
        pass


# How long to wait for the AP after a wake the camera did receive, before
# re-waking. Detection lags a wake by ~25s (26.2s and 22.3s measured 2026-08-24
# on the two models), so a window shorter than that is guaranteed to come back
# empty and burn an extra wake — which is exactly what the E8 2.0 Pro hit on
# every sync, since it never acks and so always took this path.
_AP_BOOT_CHECK_SECS = 30.0

# How long to spend asking whether the AP is *already* up, when BLE never saw
# the camera. Nothing was woken, so there is no boot latency to wait out; the
# only question is whether some earlier wake left the radio on. Long enough for
# a couple of polls to survive scan throttling, and no longer.
_AP_ALREADY_UP_SECS = 10.0


class CameraUnreachable(RuntimeError):
    """We established the camera is not there, and stopped early on purpose.

    Distinct from the RuntimeErrors that surface a failure we did not predict:
    those print a traceback tail because the stack is the diagnosis. Here the
    message is the entire diagnosis, so printing anything more is noise at
    someone standing in a paddock.
    """


class WakeOutcome(Enum):
    """What one BLE wake attempt established.

    Collapsing these into a bool threw away the two most useful facts. ACKED and
    SENT both mean the camera received the payload — the E8 2.0 Pro never acks
    and wakes regardless — while NOT_FOUND is the only outcome that says
    anything definite about the camera being absent. ABANDONED means we
    stopped the attempt ourselves and learned nothing from it.
    """

    ACKED = "acked"
    SENT = "sent"
    NOT_FOUND = "not_found"
    FAILED = "failed"
    ABANDONED = "abandoned"


def _next_wake_action(
    outcome: WakeOutcome, presence: bool | None, attempt: int, max_attempts: int
) -> str:
    """Decide what to do after one BLE wake: "proceed", "rewake" or "bail".

    An ack short-circuits straight to the join. Otherwise we lean on AP
    presence, which on macOS 26 is three-state: True/False/None, where None
    means a rate-limited scan couldn't tell us.

    None re-wakes like False does. That is not the "never read None as absent"
    rule being broken — that rule protects callers who would give up on a live
    camera. Here the cost of guessing wrong is one extra idempotent wake, so
    when we can't tell, we wake again.

    "bail" needs two independent negatives agreeing, twice: BLE completed a scan
    without seeing the camera, *and* a scan for its AP came back definitely
    absent. Either alone is not enough — BLE could be having a bad moment, and a
    throttled WiFi scan reports None rather than False — but a camera that is
    neither advertising nor serving an AP is not there, and grinding through the
    remaining wakes, the AP wait and the join costs ~208s to learn nothing. We
    still never bail on the first attempt, so one transient cannot strand a
    camera that is really present.

    Out of attempts we otherwise proceed anyway: `networksetup` reports "Could
    not find network" when the AP really is down, so the join is our other
    oracle.
    """
    if outcome is WakeOutcome.ACKED or presence is True:
        return "proceed"
    if outcome is WakeOutcome.NOT_FOUND and presence is False and attempt > 1:
        return "bail"
    if attempt < max_attempts:
        return "rewake"
    return "proceed"


def _presence_after_wake(
    ssid: str, outcome: WakeOutcome, stop: Callable[[], bool] | None = None
) -> bool | None:
    """Check for the AP, with a window sized to what the wake attempt achieved.

    An ack settles it — don't spend time scanning for what we know is coming.
    After a wake the camera received, allow for the full ~25s detection lag;
    checking sooner always reads "absent" during it and burns wake attempts.
    When BLE never saw the camera nothing was woken, so there is no boot to wait
    out and the only question is whether the AP is already up.
    """
    from bushdump import wifi

    if outcome is WakeOutcome.ACKED:
        return None
    window = _AP_ALREADY_UP_SECS if outcome is WakeOutcome.NOT_FOUND else _AP_BOOT_CHECK_SECS
    return wifi.wait_for_ssid(ssid, timeout=window, stop=stop)


def _enter_pressed() -> bool:
    """Has the user hit Enter since we last looked? Consumes the line if so."""
    if not sys.stdin.isatty():
        return False
    try:
        ready, _, _ = select.select([sys.stdin], [], [], 0)
    except (OSError, ValueError):
        return False
    if not ready:
        return False
    sys.stdin.readline()
    return True


def _camera_identity(cam: config.Camera) -> wifi.Identity:
    """Is the network we are on this camera's? See `wifi.identify`."""
    from bushdump import wifi

    return wifi.identify(cam.ssid, cam.profile_id, wifi.observe())


def _speedup_hint(cam: config.Camera) -> None:
    """Say how to skip this wait next time, when nothing could recognise the network.

    The helper app names the network outright; failing that, a recorded
    ProfileID recognises it. With neither we can't tell we are already on the
    camera's AP, which is the common case on site and costs a wake and a join.
    """
    if cam.profile_id or helper.current() is not None:
        return
    _out(
        "  (can't tell which WiFi network this Mac is on, so this always wakes and "
        f"joins. To skip that when already connected: {helper.INSTALL_HINT}, or "
        f"`bushdump identify {cam.name}`)"
    )


_ALREADY_ON_PATIENCE_SECS = 5.0


def _camera_answers(cam: config.Camera) -> bool:
    """Is a camera answering on the network we are on? Liveness, never identity.

    Every camera answers on the same address, so this says nothing about which
    one it is. What it catches is a network match that has outlived the AP:
    macOS goes on reporting a network after the camera's WiFi has gone off, and
    its ProfileID for minutes longer (see `docs/macos.md`).
    """
    from bushdump.camera import CameraClient

    with CameraClient(cam.camera_host) as client:
        return client.wait_until_ready(timeout=_ALREADY_ON_PATIENCE_SECS)


class _WaitWatch:
    """The two reasons to stop waiting on a camera, as a `stop` callable.

    Either we turn out to be on its AP already — macOS often auto-joins the
    moment the network comes up, while we are still waking or scanning — or the
    user pressed Enter because they can see something we can't. `on_ap` sticks;
    an Enter skips one wait and is then spent.
    """

    _PROBE_EVERY_SECS = 3.0

    def __init__(self, cam: config.Camera, *, probe: bool = True) -> None:
        self._cam = cam
        self._probe = probe
        self.on_ap = False
        self._skipped = False
        self._next_probe = 0.0

    def __call__(self) -> bool:
        from bushdump import wifi

        if self.on_ap or self._skipped:
            return True
        if _enter_pressed():
            self._skipped = True
            _out("  (Enter — skipping this wait)")
        elif self._probe and time.monotonic() >= self._next_probe:
            self.on_ap = _camera_identity(self._cam) is wifi.Identity.MATCH
            self._next_probe = time.monotonic() + self._PROBE_EVERY_SECS
        return self.on_ap or self._skipped

    def take_skip(self) -> bool:
        skipped, self._skipped = self._skipped, False
        return skipped


def _remember_profile(cam: config.Camera) -> None:
    """Record this camera's ProfileID if the helper confirms we are on its network.

    Keeps the fallback primed for the day the helper isn't there — Location
    switched off, a rebuild that lost its grant. Best-effort: it rides on
    commands that have real work to do, so it never fails them.
    """
    from bushdump import wifi

    profile = wifi.profile_to_record(cam.ssid, cam.profile_id, wifi.observe())
    if profile is None:
        return
    try:
        config.set_camera_key(cam.name, "profile_id", profile)
    except (OSError, ValueError):
        return
    cam.profile_id = profile
    _out(f"  (recorded {cam.name}'s network ProfileID {profile[:8]}… in the config)")


def _already_on(cam: config.Camera) -> None:
    _remember_profile(cam)
    _out(f"Already on {cam.name}'s network — skipping wake+join.")
    # We are sitting on the camera's AP without having joined it here, and
    # sync still owes the user the "rejoin your normal network" reminder.
    _note_joined_ap()


def _require_joined(cam: config.Camera, *, strict: bool) -> None:
    """`--joined`: trust the user that we are on the camera's AP, within limits.

    A network known to be something else is refused outright — that is how one
    camera's photos end up filed under another. When we simply can't
    tell, the user's word is enough to read from a camera but not (`strict`) to
    delete from one.
    """
    from bushdump import wifi

    identity = _camera_identity(cam)
    if identity is wifi.Identity.MISMATCH:
        raise CameraUnreachable(
            f"{cam.name}: --joined, but this Mac is not on {cam.name}'s network. "
            f"Join {cam.ssid!r}, or drop --joined."
        )
    if identity is wifi.Identity.MATCH:
        _already_on(cam)
        return
    if strict:
        raise CameraUnreachable(
            f"{cam.name}: --joined, but nothing confirms this network is {cam.name}'s, "
            f"and that is not enough to delete on. Run it without --joined, or first "
            f"{helper.INSTALL_HINT} or `bushdump identify {cam.name}`."
        )
    _out(f"  (--joined: can't confirm this is {cam.name}'s network — taking your word for it)")
    _note_joined_ap()


def _wake_join(
    cam: config.Camera,
    attempts: int = 3,
    *,
    joined: bool = False,
    strict: bool = False,
    prove: bool = False,
) -> bool:
    """BLE-wake then WiFi-join a camera (shared by stats/ls/clock/sync/prune).

    The camera's BLE wake is flaky: it can silently no-op, leaving the AP off so
    the join never finds the network. So the *wake* is what we retry — re-waking
    is cheap and idempotent, and it clears most transient failures. Once we stop
    waking we wait for the AP and join once, generously: the join itself is not
    flaky, it just needs the radio to be up.

    A camera answering on `camera_host` proves nothing by itself — every camera
    answers on that same address. What identifies one is its SSID, so the
    wake+join is skipped only when `wifi.identify` says we are on it already.
    That check keeps running through every wait below, because macOS frequently
    auto-joins the AP while we are still waking or scanning for it.

    A match at the outset still has to be backed by a camera that answers. When
    none does, the match is left over from an AP that has since gone off, so
    the sources that produced it are ignored and the full wake+join runs.

    `prove` takes no shortcut: it insists on a fresh join by SSID, which is what
    `identify` needs before it records anything. Returns whether this call
    joined by SSID.

    Every wait can also be cut short with Enter. Skipping the wake goes straight
    to the join; skipping the join goes straight to the camera, and whichever
    command called us finds out there whether the skip was right.
    """
    from bushdump import wifi

    if joined:
        _require_joined(cam, strict=strict)
        return False

    if not prove:
        if _camera_identity(cam) is not wifi.Identity.MATCH:
            _speedup_hint(cam)
        elif _camera_answers(cam):
            _already_on(cam)
            return False
        else:
            _out(
                f"This Mac still reports {cam.name}'s network, but the camera is not "
                "answering — its WiFi has gone off. Waking it."
            )
            prove = True
    watch = _WaitWatch(cam, probe=not prove)

    if not cam.ble_address:
        _out("No BLE address configured — skipping wake (turn WiFi on yourself).")
    else:
        if sys.stdin.isatty():
            _out("  (press Enter to skip any wait below)")
        skipped = False
        for attempt in range(1, attempts + 1):
            outcome = _wake_and_report(cam.ble_address, cam.name, stop=watch)
            presence = None
            if outcome is not WakeOutcome.ABANDONED:
                presence = _presence_after_wake(cam.ssid, outcome, stop=watch)
            if watch.on_ap:
                _already_on(cam)
                return False
            if skipped := watch.take_skip():
                break
            action = _next_wake_action(outcome, presence, attempt, attempts)
            if action == "proceed":
                break
            if action == "bail":
                raise CameraUnreachable(
                    f"{cam.name}: BLE scanned without seeing the camera and its AP "
                    f"{cam.ssid!r} is not in range either — it is asleep or out of range. "
                    "Nothing to join."
                )
            _out(f"  (attempt {attempt}/{attempts}: AP not up yet — re-waking)")

        if not skipped:
            _out(f"Waiting for AP '{cam.ssid}'...")
            found = wifi.wait_for_ssid(cam.ssid, stop=watch)
            if watch.on_ap:
                _already_on(cam)
                return False
            if watch.take_skip():
                pass
            elif found is False:
                _out("  AP never appeared — trying the join anyway.")
            elif found is None:
                _out("  Couldn't tell (macOS hides network names) — trying the join anyway.")

    _out(f"Joining WiFi '{cam.ssid}'...")
    joined_by_ssid = wifi.join(cam.ssid, cam.password, timeout=45.0, stop=watch)
    _note_joined_ap()
    _remember_profile(cam)
    return joined_by_ssid


def _resolve_camera(name: str) -> config.Camera | None:
    """Look up a camera by name; print an error and return None if not found."""
    cfg = config.load_config()
    cam = cfg.cameras.get(name)
    if cam is None:
        print(
            f"Unknown camera {name!r}. Configured: {', '.join(cfg.cameras) or '(none)'}",
            file=sys.stderr,
        )
    return cam


@_handle_expected_camera_errors
def cmd_identify(args: argparse.Namespace) -> int:
    """Record the ProfileID of a camera's network, so it can be recognised later.

    The fallback for a Mac without the helper app. Recording only happens when
    we are provably on that camera's network: something names it for us, or we
    join it by SSID here and now.
    """
    from bushdump import wifi

    cam = _resolve_camera(args.name)
    if cam is None:
        return 1
    if wifi.identify(cam.ssid, None, wifi.observe()) is wifi.Identity.MATCH:
        print(f"On '{cam.ssid}'.")
    elif not _wake_join(cam, prove=True):
        print(
            f"Did not join {cam.ssid!r} by name, so nothing recorded — that join is "
            "the only proof of which camera this is.",
            file=sys.stderr,
        )
        return 1

    # The dynamic store can lag the join by a moment.
    profile = wifi.current_profile_id()
    for _ in range(10):
        if profile:
            break
        time.sleep(0.5)
        profile = wifi.current_profile_id()
    if not profile:
        print(
            "macOS reports no ProfileID for this network — nothing recorded. "
            f"{helper.INSTALL_HINT} is the other way to recognise it.",
            file=sys.stderr,
        )
        return 1

    if profile == cam.profile_id:
        print(f"{cam.name}: ProfileID {profile[:8]}… confirmed, already recorded.")
        return 0
    config.set_camera_key(cam.name, "profile_id", profile)
    was = f" (was {cam.profile_id[:8]}…)" if cam.profile_id else ""
    print(f"{cam.name}: recorded ProfileID {profile[:8]}…{was} in {config.CONFIG_PATH}")
    return 0


def cmd_helper(args: argparse.Namespace) -> int:
    """Install the WiFi helper app, or report on it."""
    if args.action == "install":
        try:
            identity = helper.install()
        except helper.HelperError as e:
            print(f"Error: {e}", file=sys.stderr)
            return 1
        print(f"Installed {helper.APP_PATH}")
        if identity is None:
            print(
                "  Signed ad-hoc (no code-signing identity in the keychain): macOS will "
                "ask for Location again after every rebuild."
            )
        print("Asking for Location permission — click Allow if macOS prompts...")
        helper.run("authorize", timeout=150.0)

    if not helper.installed():
        print(f"Not installed. Run {helper.INSTALL_HINT}.")
        return 1
    reply = helper.current()
    if reply is None:
        print(
            f"{helper.APP_NAME} is installed but not allowed to read network names. Enable "
            "it under System Settings → Privacy & Security → Location Services."
        )
        return 1
    print(f"{helper.APP_NAME} is working. Current WiFi network: {reply.ssid or '(none)'}")
    return 0


@_handle_expected_camera_errors
def cmd_stats(args: argparse.Namespace) -> int:
    from bushdump.camera import CameraClient

    cam = _resolve_camera(args.name)
    if cam is None:
        return 1
    _wake_join(cam, joined=args.joined)
    with CameraClient(cam.camera_host) as client:
        print("Waiting for camera to respond...")
        if not client.wait_until_ready():
            print("Camera did not respond over HTTP — wrong network?", file=sys.stderr)
            return 1
        print("Camera ready.")
        _cache_identity(client, args.name)
        s = client.stats()
        sd_pct = round(s.sd_used_kb / s.sd_total_kb * 100) if s.sd_total_kb else 0
        sd_used_gb = s.sd_used_kb / (1024 * 1024)
        sd_total_gb = s.sd_total_kb / (1024 * 1024)
        ext = "  (ext power)" if s.ext_power else ""
        ident = config.load_meta().get(args.name, {})
        if ident:
            model_str = " ".join(filter(None, [ident.get("brand"), ident.get("product")]))
            ver = ident.get("ver", "")
            print(f"Model:       {model_str}  {ver}".rstrip())
        print(f"Battery:     {s.battery}%{ext}")
        print(f"Temperature: {s.temperature}°C")
        print(f"SD card:     {sd_used_gb:.1f} / {sd_total_gb:.1f} GB used ({sd_pct}%)")
        print(f"Files:       {s.photo_count} photos, {s.video_count} videos")
        _run_health_checks(client, cam, interactive=False)
    return 0


@_handle_expected_camera_errors
def cmd_settings(args: argparse.Namespace) -> int:
    from bushdump.camera import CameraClient

    cam = _resolve_camera(args.name)
    if cam is None:
        return 1
    _wake_join(cam, joined=args.joined)
    with CameraClient(cam.camera_host) as client:
        print("Waiting for camera to respond...")
        if not client.wait_until_ready():
            print("Camera did not respond over HTTP — wrong network?", file=sys.stderr)
            return 1
        print("Camera ready.")
        try:
            settings = client.get_settings()
        except RuntimeError as e:
            print(str(e), file=sys.stderr)
            return 1
    for key, value in settings.items():
        print(f"{key}: {value}")
    return 0


@_handle_expected_camera_errors
def cmd_clock(args: argparse.Namespace) -> int:
    import json

    from bushdump.camera import CameraClient

    cam = _resolve_camera(args.name)
    if cam is None:
        return 1
    _wake_join(cam, joined=args.joined)
    with CameraClient(cam.camera_host) as client:
        print("Waiting for camera to respond...")
        if not client.wait_until_ready():
            print("Camera did not respond over HTTP — wrong network?", file=sys.stderr)
            return 1
        print("Camera ready.")
        now_utc = datetime.datetime.now(datetime.UTC)
        now_local = datetime.datetime.now()
        print(f"Laptop UTC:   {now_utc.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"Laptop local: {now_local.strftime('%Y-%m-%d %H:%M:%S')}")
        ti = client.time_info()
        print("Camera /cmd/info/4:")
        print(json.dumps(ti, indent=2) if ti is not None else "  (no JSON response)")

        if not args.sync:
            return 0

        try:
            answer = input("\nSet camera clock to current UTC now? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return 0
        if answer.strip().lower() != "y":
            print("Cancelled.")
            return 0

        client.set_clock(datetime.datetime.now(datetime.UTC))
        ti = client.time_info()
        print("\nCamera /cmd/info/4 after sync:")
        print(json.dumps(ti, indent=2) if ti is not None else "  (no JSON response)")
    return 0


@_handle_expected_camera_errors
def cmd_ls(args: argparse.Namespace) -> int:
    from bushdump.camera import CameraClient

    cam = _resolve_camera(args.name)
    if cam is None:
        return 1
    _wake_join(cam, joined=args.joined)
    with CameraClient(cam.camera_host) as client:
        print("Waiting for camera to respond...")
        if not client.wait_until_ready():
            print("Camera did not respond over HTTP — wrong network?", file=sys.stderr)
            return 1
        print("Camera ready.")
        state = config.load_state()
        cam_state = state.get(cam.name, {})
        print("Listing files...")

        def on_page(n: int) -> None:
            print(f"  ... {n} files")

        all_files = client.list_all_files(on_page=on_page)
        total = 0
        pending = 0
        for media in MEDIA_TYPES:
            type_code = _MEDIA_TYPE_CODE[media]
            watermark = cam_state.get(media)
            available = [f for f in all_files if f.type == type_code]
            to_dl = {f.id for f in sync.files_to_download(available, watermark)}
            for f in available:
                marker = "*" if f.id in to_dl else " "
                size_kb = f.size // 1024
                print(f"  {marker} {f.name}  {f.date}  {size_kb:>8} KB")
                total += 1
                if f.id in to_dl:
                    pending += 1
    print(f"\n{total} files on camera — {pending} would be downloaded (* = new).")
    return 0


@_handle_expected_camera_errors
def cmd_keepalive(args: argparse.Namespace) -> int:
    from bushdump.camera import CameraClient

    cam = _resolve_camera(args.name)
    if cam is None:
        return 1
    _wake_join(cam, joined=args.joined)
    with CameraClient(cam.camera_host) as client:
        print("Waiting for camera to respond...")
        if not client.wait_until_ready():
            print("Camera did not respond over HTTP — wrong network?", file=sys.stderr)
            return 1
        print(f"Camera ready — keeping alive every {args.interval:.0f}s. Ctrl+C to stop.")
        try:
            while True:
                time.sleep(args.interval)
                ok = client.keep_alive()
                ts = datetime.datetime.now().strftime("%H:%M:%S")
                print(f"  {ts}  {'ok' if ok else 'FAILED'}")
        except KeyboardInterrupt:
            print("\nStopped.")
    return 0


class NoCamerasToSync(RuntimeError):
    """`sync` with no name found no camera to work on; the message says why."""


def _current_camera(cameras: Iterable[config.Camera]) -> config.Camera | None:
    """The configured camera whose network we are on right now, if any."""
    from bushdump import wifi

    seen = wifi.observe()
    return next(
        (c for c in cameras if wifi.identify(c.ssid, c.profile_id, seen) is wifi.Identity.MATCH),
        None,
    )


def _cameras_in_sync_order(
    cameras: dict[str, config.Camera], scan_timeout: float
) -> Iterator[config.Camera]:
    """The cameras a nameless `sync` should work through, found as it goes.

    The one whose network we are already on comes first and needs no BLE to
    find — it is demonstrably here, and its AP may be on a timer. Only once it
    is done do we scan for the rest, so that scan costs it nothing.
    """
    from bleak.exc import BleakBluetoothNotAvailableError

    from bushdump import ble

    current = _current_camera(cameras.values())
    if current is not None:
        _out(f"Already on {current.name}'s network — starting there.")
        yield current

    _out("Scanning for nearby cameras...")
    try:
        present = {addr for addr, _ in asyncio.run(ble.discover(timeout=scan_timeout))}
    except BleakBluetoothNotAvailableError:
        if current is not None:
            _out("Bluetooth unavailable — not looking for other cameras.", err=True)
            return
        raise NoCamerasToSync(
            "Bluetooth unavailable — use --manual-wifi to sync without BLE."
        ) from None
    nearby = [c for c in sync.cameras_present(cameras.values(), present) if c is not current]
    if nearby:
        _out(f"Found nearby: {', '.join(c.name for c in nearby)}")
    elif current is None:
        raise NoCamerasToSync(f"None of your cameras are nearby. Configured: {', '.join(cameras)}")
    yield from nearby


def cmd_sync(args: argparse.Namespace) -> int:
    global _log_file, _verbose, _joined_ap
    import httpx

    from bushdump.camera import LocalNetworkBlocked

    if args.joined and not args.name:
        _out("--joined needs a camera name: you can only be on one camera's WiFi.", err=True)
        return 1

    _verbose = args.verbose
    _joined_ap = False
    log = _open_log(args.log)
    _log_file = log
    try:
        caffeine = subprocess.Popen(["caffeinate", "-i"])
    except Exception:
        caffeine = None
    try:
        if log:
            _out(f"Logging to {log.name}")

        cfg = config.load_config()
        if not cfg.cameras:
            _out("No cameras configured. Run `bushdump register` first.", err=True)
            return 1

        if args.name:
            if args.name not in cfg.cameras:
                _out(
                    f"Unknown camera {args.name!r}. Configured: {', '.join(cfg.cameras)}",
                    err=True,
                )
                return 1
            cameras = [cfg.cameras[args.name]]
        elif args.manual_wifi:
            # Skip BLE discovery — manual mode is the escape hatch for when
            # BLE is unavailable or cameras have no stored address.
            cameras = list(cfg.cameras.values())
            _out(f"Manual WiFi mode — will prompt for: {', '.join(c.name for c in cameras)}")
        else:
            cameras = _cameras_in_sync_order(cfg.cameras, args.scan_timeout)

        state = config.load_state()
        total = 0
        all_conflicts: list[str] = []
        failed = False
        try:
            for cam in cameras:
                try:
                    result = _sync_one(
                        cam, state, args, clock_auto_sync_secs=cfg.clock_auto_sync_secs
                    )
                    total += result.downloaded
                    all_conflicts.extend(result.conflicts)
                    failed = failed or result.stopped_early
                except KeyboardInterrupt:
                    _out("\nInterrupted — progress saved up to last completed file.", err=True)
                    if all_conflicts:
                        _out_conflicts(all_conflicts)
                    return 1
                except LocalNetworkBlocked as e:
                    # Every camera would fail the same way, and each wake costs
                    # it timelapse frames, so stop rather than wake the next.
                    _out(f"  {e}", err=True)
                    if all_conflicts:
                        _out_conflicts(all_conflicts)
                    return 1
                except CameraUnreachable as e:
                    _out(f"  {e}", err=True)
                    failed = True
                except (httpx.TransportError, RuntimeError) as e:
                    # Expected on flaky hardware; the operator is standing in a
                    # paddock, so say what broke rather than how we got here.
                    _out(f"  {cam.name}: {type(e).__name__}: {e}", err=True)
                    failed = True
                except Exception:
                    _out(traceback.format_exc(), err=True)
                    failed = True
        except NoCamerasToSync as e:
            _out(str(e), err=True)
            return 1

        _out(f"\nDone — {total} new file(s).")
        if all_conflicts:
            _out_conflicts(all_conflicts)
        if _joined_ap and args.power_off:
            _out("(Camera WiFi powered off — rejoin your normal network.)")
        elif _joined_ap:
            _out(
                "(Still on the camera's WiFi — rejoin your normal network when you're done. "
                "The camera turns its WiFi off by itself once idle.)"
            )
        return 1 if failed else 0
    finally:
        if caffeine is not None:
            caffeine.terminate()
        if log:
            log.close()
        _log_file = None
        _verbose = False
        _joined_ap = False


@dataclasses.dataclass
class SyncResult:
    """What one camera's sync produced.

    `stopped_early` marks a run that gave up part-way — the download it stopped
    on is still above the watermark, so a later run picks up from there.
    """

    downloaded: int
    conflicts: list[str]
    stopped_early: bool = False


def _sync_one(
    cam: config.Camera,
    state: dict,
    args: argparse.Namespace,
    *,
    clock_auto_sync_secs: int = config.DEFAULT_CLOCK_AUTO_SYNC_SECS,
) -> SyncResult:
    import httpx

    from bushdump.camera import CameraClient

    _out(f"\n=== {cam.name} ===")

    if args.manual_wifi:
        input(f"Join WiFi '{cam.ssid}' (password: {cam.password}), then press Enter...")
        _note_joined_ap()
    else:
        _wake_join(cam, joined=args.joined)

    downloaded_count = 0
    with CameraClient(cam.camera_host) as client:
        _out("Waiting for camera to respond...")
        if not client.wait_until_ready():
            _out(f"  {cam.name}: camera did not respond over HTTP — skipping.", err=True)
            return SyncResult(0, [], stopped_early=True)
        _out("Camera ready.")
        _cache_identity(client, cam.name)
        clock_warning = _run_health_checks(
            client, cam, interactive=True, auto_sync_secs=clock_auto_sync_secs
        )

        cam_state = state.setdefault(cam.name, {})
        conflicts: list[str] = []
        stopped_early = False
        last_alive = time.monotonic()
        _out("Listing files...")

        def _on_page(n: int) -> None:
            _out(f"  … {n} files")

        all_files = client.list_all_files(on_page=_on_page)
        for media in MEDIA_TYPES:
            type_code = _MEDIA_TYPE_CODE[media]
            watermark = cam_state.get(media)
            available = [f for f in all_files if f.type == type_code]
            todo = sync.files_to_download(available, watermark)
            if getattr(args, "retry", False):
                todo_ids = {f.id for f in todo}
                extra = [
                    f
                    for f in available
                    if f.id not in todo_ids
                    and (cam.output_dir / f.name).with_name(f.name + ".error.txt").exists()
                ]
                todo = sorted(extra + todo, key=lambda f: f.date)
            truly_new = sum(1 for f in todo if watermark is None or f.date > watermark)
            _out(f"{media}: {truly_new} new of {len(available)}")
            todo_bytes = sum(f.size for f in todo)
            done_bytes = 0
            avg_bytes = 0
            avg_elapsed = 0.0
            for done_count, f in enumerate(todo, 1):
                now = time.monotonic()
                if now - last_alive > 15:
                    ok = client.keep_alive()
                    last_alive = now
                    _vout(f"  [keep-alive → {'ok' if ok else 'failed'}]")
                t0 = time.monotonic()
                is_retry = (
                    getattr(args, "retry", False)
                    and (cam.output_dir / f.name).with_name(f.name + ".error.txt").exists()
                )
                try:
                    saved = client.download(f, cam.output_dir, retry=is_retry)
                except httpx.TransportError as e:
                    # Never skip: `todo` is oldest-first and the watermark
                    # advances per file, so the next success would step over
                    # this one and nothing would ask for it again.
                    _out(
                        f"  ! {f.name}: {type(e).__name__} — stopping here. "
                        f"Re-run to resume from this file.",
                        err=True,
                    )
                    stopped_early = True
                    break
                file_elapsed = time.monotonic() - t0
                done_bytes += f.size
                if saved is not None:
                    downloaded_count += 1
                    avg_bytes += f.size
                    avg_elapsed += file_elapsed
                    parts: list[str] = [f"{downloaded_count}/{truly_new or len(todo)}"]
                    if file_elapsed > 0.01:
                        parts.append(f"{f.size / file_elapsed / 1_000_000:.1f} MB/s")
                    if avg_elapsed > 0.1:
                        avg_rate = avg_bytes / avg_elapsed
                        remaining = todo_bytes - done_bytes
                        eta_str = _fmt_eta(remaining / avg_rate)
                        parts.append(f"ETA {eta_str} ({avg_rate / 1_000_000:.1f} MB/s avg)")
                    if is_retry:
                        parts.append("retry")
                    saved_name = saved.name
                    if saved_name != f.name:
                        _out(f"  ! {f.name} conflicts — saved as {saved_name}", err=True)
                        conflicts.append(f"{cam.name}: {f.name} saved as {saved_name}")
                    _out(f"  ↓ {saved_name}  [{', '.join(parts)}]")
                    if saved.with_name(saved.name + ".error.txt").exists():
                        _out(
                            f"  ! validation failed — see {saved.name}.error.txt",
                            err=True,
                        )
                else:
                    _vout(f"  = {f.name}  [{done_count}/{len(todo)}]  (already on disk)")
                # Advance even for already-on-disk files — clean re-runs
                # shouldn't re-check this window.
                cam_state[media] = f.date
                config.save_state(state)
            if stopped_early:
                # The link is unhealthy — the next media type would only
                # stop the same way.
                break

        if clock_warning is not None:
            _out("  Clock still out of sync:", err=True)
            _warn_line(clock_warning)

        if args.power_off:
            client.power_off()

    return SyncResult(downloaded_count, conflicts, stopped_early)


_CAMERA_BLE_HINTS = ("cam8z8", "trail cam", "gardepro", "dsoon", "campark")


def _is_camera_ble(name: str | None) -> bool:
    if not name:
        return False
    low = name.lower()
    return any(h in low for h in _CAMERA_BLE_HINTS)


def _mark(is_cam: bool) -> str:
    """Filled diamond for camera candidates; outline diamond otherwise."""
    return "◆" if is_cam else "◇"


def _format_candidate_row(row: str, is_cam: bool, *, tty: bool | None = None) -> str:
    if not is_cam:
        return row
    if tty is None:
        tty = sys.stdout.isatty()
    if not tty:
        return row
    return f"\033[1;33m{row}\033[0m"


def _print_ble_found(address: str, name: str | None) -> None:
    is_cam = _is_camera_ble(name)
    row = f"  {_mark(is_cam)}  {name or '(unnamed)'}   {address}"
    print(_format_candidate_row(row, is_cam))


def _print_wifi_found(ssid: str) -> None:
    from bushdump import wifi

    is_cam = wifi.is_likely_camera_ssid(ssid)
    row = f"  {_mark(is_cam)}  {ssid}"
    print(_format_candidate_row(row, is_cam))


def _sorted_devices(devices: list[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    """Camera candidates first, then other named devices, then unnamed."""

    def key(d: tuple[str, str | None]) -> tuple[int, str]:
        addr, name = d
        if _is_camera_ble(name):
            return (0, (name or "").lower())
        if name is not None:
            return (1, name.lower())
        return (2, addr.lower())

    return sorted(devices, key=key)


def cmd_ble(args: argparse.Namespace) -> int:
    from bleak.exc import BleakBluetoothNotAvailableError

    from bushdump import ble

    print(f"Watching for BLE devices for {args.timeout:.0f}s...")
    try:
        if not asyncio.run(ble.watch(args.timeout, _print_ble_found)):
            print("  (none found)")
    except BleakBluetoothNotAvailableError:
        print(
            "Bluetooth unavailable — check macOS Privacy & Security settings.\n"
            "To sync without BLE: manually join the camera's WiFi AP,"
            " then run `bushdump sync --manual-wifi`.",
            file=sys.stderr,
        )
        return 1
    return 0


def cmd_wifi(args: argparse.Namespace) -> int:
    from bushdump import wifi

    # Bail before the watch window: without the framework every iteration would
    # re-fail the same import for `timeout` seconds before saying so.
    if not wifi.corewlan_available():
        print(wifi.diagnose_scan(framework=False, seen=None, named=0), file=sys.stderr)
        return 1

    timeout = args.timeout if args.timeout is not None else 8.0
    print(f"Watching for WiFi networks for {timeout:.0f}s...")
    outcome = wifi.watch_ssids(timeout, _print_wifi_found)
    if outcome.problem:
        print(f"  {outcome.problem}", file=sys.stderr)
    # An empty list is an answer, not a failure: on macOS 26 the names are
    # redacted and it is the permanent state. Only a scan that never ran fails.
    return 0 if outcome.scanned else 1


@_handle_expected_camera_errors
def cmd_sleep(args: argparse.Namespace) -> int:
    """Turn off the WiFi of the camera we are on. Never wakes one to do it."""
    from bushdump import wifi
    from bushdump.camera import CameraClient

    if args.name is None:
        cam = _current_camera(config.load_config().cameras.values())
        if cam is None:
            print(
                "Can't tell that this Mac is on a camera's network — name the camera, "
                "or join its WiFi first.",
                file=sys.stderr,
            )
            return 1
    else:
        cam = _resolve_camera(args.name)
        if cam is None:
            return 1
        identity = _camera_identity(cam)
        if identity is wifi.Identity.MISMATCH:
            print(
                f"Not on {cam.name}'s network, so its WiFi can't be turned off from here. "
                f"Join {cam.ssid!r} first.",
                file=sys.stderr,
            )
            return 1
        if identity is wifi.Identity.UNKNOWN:
            print(f"  (can't confirm this is {cam.name}'s network — taking your word for it)")

    with CameraClient(cam.camera_host) as client:
        if not client.wait_until_ready(timeout=_ALREADY_ON_PATIENCE_SECS):
            print(f"{cam.name} is not answering — its WiFi is already off.")
            return 0
        client.power_off()
    print(f"{cam.name}: WiFi off.")
    return 0


def cmd_wake(args: argparse.Namespace) -> int:
    from bushdump import wifi

    cam = _resolve_camera(args.name)
    if cam is None:
        return 1
    if not cam.ble_address:
        print(f"Camera {args.name!r} has no BLE address configured.", file=sys.stderr)
        return 1
    _wake_and_report(cam.ble_address, cam.name)
    if cam.ssid and wifi.corewlan_available():
        print(f"Waiting for AP '{cam.ssid}' to appear...")
        found = wifi.wait_for_ssid(cam.ssid)
        if found is True:
            print(f"AP '{cam.ssid}' is up.")
        elif found is False:
            print(f"AP '{cam.ssid}' did not appear — try waking again.")
        else:
            # Never spin here: this is what hung at site before.
            print(f"Couldn't tell whether '{cam.ssid}' is up — macOS hides network names.")
            print("Try joining it from the WiFi menu, or run `bushdump sync --manual-wifi`.")
    return 0


class _WakeAbandoned(Exception):
    """`stop` fired while a BLE wake was still in flight."""


async def _wake_unless(address: str, stop: Callable[[], bool] | None) -> bytes | None:
    """Run the BLE wake, abandoning it as soon as `stop` says to.

    A scan for a camera BLE can't see runs its full 20s, and that is exactly
    when the wait is pointless: an earlier wake has usually landed and the AP is
    already up. `stop` does blocking I/O, so it is polled off the event loop.
    """
    from bushdump import ble

    wake = asyncio.ensure_future(ble.wake_wifi(address))
    while True:
        done, _ = await asyncio.wait({wake}, timeout=0.5)
        if done:
            return wake.result()
        if stop is not None and await asyncio.to_thread(stop):
            wake.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await wake
            raise _WakeAbandoned


def _wake_and_report(
    address: str, label: str, stop: Callable[[], bool] | None = None
) -> WakeOutcome:
    """Wake the camera by address, reporting what the attempt established.

    The ack is one-directional evidence: when it comes back the camera really
    did accept the wake, but silence proves nothing — cameras frequently wake
    without acking, so SENT is not a failure. NOT_FOUND is the outcome that
    carries real information, and it is printed plainly because that is the line
    you want to read standing in a paddock wondering why nothing happened.
    """
    from bleak.exc import BleakBluetoothNotAvailableError

    from bushdump import ble

    _out(f"Waking {label} over BLE to bring its WiFi up...")
    try:
        reply = asyncio.run(_wake_unless(address, stop))
    except _WakeAbandoned:
        return WakeOutcome.ABANDONED
    except ble.DeviceNotFound:
        _out("  (BLE scan finished without seeing this camera — asleep, or out of range)")
        return WakeOutcome.NOT_FOUND
    except BleakBluetoothNotAvailableError:
        _out("  (Bluetooth unavailable — check macOS Privacy & Security settings.)")
        return WakeOutcome.FAILED
    except Exception as e:
        _out(f"  (BLE wake failed: {e})")
        return WakeOutcome.FAILED
    if reply is None:
        _out("  (wake sent, camera did not ack — some models never do, and wake anyway)")
        return WakeOutcome.SENT
    try:
        text = reply.decode("utf-8").strip()
    except UnicodeDecodeError:
        text = reply.hex()
    _out(f"  camera ack: {text!r}")
    return WakeOutcome.ACKED


def _pick_ble_device(timeout: float) -> tuple[str, str | None] | None:
    from bleak.exc import BleakBluetoothNotAvailableError

    from bushdump import ble

    while True:
        print(f"\nWatching for BLE devices for {timeout:.0f}s...")
        try:
            devices = _sorted_devices(asyncio.run(ble.watch(timeout, _print_ble_found)))
        except BleakBluetoothNotAvailableError:
            print(
                "Bluetooth unavailable — check macOS Privacy & Security settings.",
                file=sys.stderr,
            )
            return None
        if devices:
            print("\nDevices found:")
            for i, (addr, name) in enumerate(devices):
                is_cam = _is_camera_ble(name)
                sym = (_mark(True) + "  ") if is_cam else "   "
                row = f"  {f'[{i}]':<4}  {sym}{name or '(unnamed)'}   {addr}"
                print(_format_candidate_row(row, is_cam))
        prefix = "Pick a number, " if devices else ""
        choice = input(f"{prefix}[r] to watch again, blank to cancel: ").strip().lower()
        if choice == "":
            return None
        if choice == "r":
            continue
        if choice.isdigit() and devices and 0 <= int(choice) < len(devices):
            return devices[int(choice)]
        print("Didn't understand that.")


def _pick_ssid(timeout: float) -> str | None:
    from bushdump import wifi

    while True:
        print(f"\nWatching for WiFi networks for {timeout:.0f}s (the AP can take a few seconds)...")
        outcome = wifi.watch_ssids(timeout, _print_wifi_found)
        ssids, problem = outcome.ssids, outcome.problem
        if ssids:
            print("\nNetworks found:")
            for i, ssid in enumerate(ssids):
                is_cam = wifi.is_likely_camera_ssid(ssid)
                sym = (_mark(True) + "  ") if is_cam else "   "
                row = f"  {f'[{i}]':<4}  {sym}{ssid}"
                print(_format_candidate_row(row, is_cam))
        elif problem:
            print(f"  {problem}")
        prefix = "Pick a number, " if ssids else ""
        raw = input(f"{prefix}[r] watch again, [m] enter manually, blank to cancel: ")
        choice = raw.strip().lower()
        if choice == "":
            return None
        if choice == "r":
            continue
        if choice == "m":
            return input("SSID: ").strip() or None
        if choice.isdigit() and ssids and 0 <= int(choice) < len(ssids):
            return ssids[int(choice)]
        print("Didn't understand that.")


def _prompt_name(prompt: str) -> str | None:
    while True:
        name = input(prompt).strip()
        if not name:
            return None
        if config.camera_exists(name):
            print(f"'{name}' already exists — pick another.")
            continue
        return name


def cmd_register(args: argparse.Namespace) -> int:
    from bushdump import wifi
    from bushdump.camera import CameraClient

    if config.write_config_template():
        print(f"Wrote config template to {config.CONFIG_PATH}")

    device = _pick_ble_device(args.timeout)
    if device is None:
        print("Cancelled.")
        return 1
    address, adv_name = device

    _wake_and_report(address, adv_name or address)

    ssid = _pick_ssid(args.wifi_timeout)
    if not ssid:
        print("No WiFi selected. Cancelled.")
        return 1

    entered = input(f"WiFi password [{config.DEFAULT_PASSWORD}]: ").strip()
    password = entered or config.DEFAULT_PASSWORD

    print(f"\nJoining '{ssid}'...")
    try:
        wifi.join(ssid, password)
    except Exception as e:
        print(f"Couldn't join WiFi: {e}", file=sys.stderr)
        return 1

    with CameraClient() as client:
        print("Waiting for the camera to respond...")
        if not client.wait_until_ready():
            print("Camera didn't respond over HTTP — wrong network?", file=sys.stderr)
            return 1
        print("\nConnected: " + client.describe())

    name = _prompt_name("\nEnter a short name to save this camera (blank to discard): ")
    if name is None:
        print("Discarded — nothing saved.")
        return 1

    config.add_camera(name, ble_address=address, ssid=ssid, password=password)
    print(f"Saved '{name}'. Try it with:  bushdump sync {name}")
    return 0


# A .part is a download caught mid-write, so backing one up is never useful — on
# the far side it is indistinguishable from a complete file. They stay valuable
# *locally*: the next sync reopens the same path with "wb" and validates size and
# media before renaming, so they self-heal, and finding one tells you a sync was
# interrupted. Excluded from the verify pass as well as the transfer, or each one
# would simply swap a "on server, not present locally" warning for a "differs
# from server" one. `.DS_Store` is here for the same reason from the other
# direction: Finder writes one whenever you open the folder, it is meaningless
# on a NAS, and one that got copied up in the past then vanished locally is
# exactly what the "non-media file on server" warning kept reporting.
# Anything else unexpected on either side is still reported.
_RSYNC_EXCLUDES = ["--exclude=*.part", "--exclude=*.part2", "--exclude=.DS_Store"]


def _backup_one(
    cam: config.Camera,
    args: argparse.Namespace,
    cfg: config.AppConfig,
    backups: dict,
    rsync_bin: str,
    src: str,
    dst: str,
) -> dict:
    """Run backup for one camera; print progress. Mutates backups[cam.name] in-place."""
    from bushdump.backup import (
        advance_watermark,
        date_from_name,
        media_names_of_kind,
        parse_rsync_extra,
        parse_rsync_pending,
        parse_rsync_transfer_count,
        rsync_has_summary,
        safe_watermark,
        validate_watermark,
    )
    from bushdump.prune import scan_local_dir

    _FAIL: dict = {
        "ok": False,
        "media": {},
        "warnings": [],
        "pending_by_type": [],
        "wm_advanced": [],
    }
    _KIND = {"Photo": "JPG", "Video": "MP4"}

    cam_backups = backups.setdefault(cam.name, {})

    for media, wm in cam_backups.items():
        if not validate_watermark(wm):
            print(
                f"Error: backup watermark for {cam.name}/{media} in "
                f"{config.BACKUPS_PATH} is not a valid timestamp: {wm!r}\n"
                f"Expected format: YYYY-MM-DD HH:MM:SS (zero-padded, e.g. "
                f"2026-06-12 07:40:00)",
                file=sys.stderr,
            )
            return _FAIL

    if not args.verify_only and not args.dry_run:
        print(f"  Transferring → {dst} ...")
        transfer_cmd = [rsync_bin, "-rlt", "--partial", "--stats", *_RSYNC_EXCLUDES]
        transfer_cmd += cfg.backup.args
        if args.verbose:
            transfer_cmd.append("-v")
        transfer_cmd += [src, dst]
        proc = subprocess.Popen(transfer_cmd, stdout=subprocess.PIPE, text=True)
        stats_lines: list[str] = []
        assert proc.stdout
        for line in proc.stdout:
            if args.verbose:
                sys.stdout.write(line)
                sys.stdout.flush()
            stats_lines.append(line)
        proc.wait()
        stats_text = "".join(stats_lines)
        transferred = parse_rsync_transfer_count(stats_text)
        if transferred is not None:
            t_str = f"{transferred} file(s) transferred"
            print(f"  {_ansi(t_str, '32') if transferred > 0 else t_str}.")
        if proc.returncode != 0:
            print(
                f"  rsync transfer exited {proc.returncode} — continuing to verify ...",
                file=sys.stderr,
            )

    verify_cmd = [rsync_bin, "-rltnv", "--delete", "--itemize-changes", *_RSYNC_EXCLUDES]
    if args.checksum:
        verify_cmd.append("-c")
    verify_cmd += [src, dst]
    method = "byte-checked (rsync -c)" if args.checksum else "size+mtime verified"
    print("")
    print(f"  Verifying ({method}) ...")
    verify_result = subprocess.run(verify_cmd, capture_output=True, text=True)
    if args.verbose and verify_result.stdout.strip():
        print(verify_result.stdout.rstrip())
    if verify_result.returncode != 0:
        print(f"  rsync verify failed (exit {verify_result.returncode}):", file=sys.stderr)
        if verify_result.stderr.strip():
            print(verify_result.stderr.strip(), file=sys.stderr)
        print("  Backup watermark NOT advanced.", file=sys.stderr)
        return _FAIL

    if not rsync_has_summary(verify_result.stdout):
        print(
            "  Error: rsync produced no completion summary — connection may have failed silently. "
            "Backup watermark NOT advanced.",
            file=sys.stderr,
        )
        return _FAIL

    pending_names = parse_rsync_pending(verify_result.stdout)
    extra_names = parse_rsync_extra(verify_result.stdout)
    local_files = scan_local_dir(cam.output_dir)
    local_names_all = set(local_files.keys())

    def _date_range(names: set[str]) -> str:
        dates = sorted(d for n in names if (d := date_from_name(n)) is not None)
        return f"{dates[0][:10]} → {dates[-1][:10]}" if dates else "—"

    warnings: list[str] = []
    wm_advanced: list[str] = []
    pending_by_type: list[str] = []
    media_results: dict[str, dict] = {}

    for media in args.media:
        kind = _KIND[media]
        local_names = media_names_of_kind(local_names_all, kind)
        pending_canon = media_names_of_kind(pending_names, kind)
        sidecar_blocked = media_names_of_kind(
            {n for n, lf in local_files.items() if lf.has_error_sidecar}, kind
        )
        blocked = pending_canon | sidecar_blocked
        computed = safe_watermark(local_names, blocked)
        stored = cam_backups.get(media)
        new_wm, regressed = advance_watermark(computed, stored)
        if regressed:
            warnings.append(
                f"{media}: computed watermark ({computed}) is before stored "
                f"({stored}) — keeping stored"
            )
        if not args.dry_run and new_wm is not None:
            cam_backups[media] = new_wm

        total_local = len(local_names)
        confirmed_names = local_names - pending_canon
        on_server = len(confirmed_names)
        still_pending = len(pending_canon)
        did_advance = new_wm != stored

        if args.dry_run:
            if did_advance:
                wm_tag = f"{stored or '(none)'} → {new_wm}  [would advance, dry-run]"
            elif stored is not None:
                wm_tag = f"{new_wm}  [no change]"
            else:
                wm_tag = "(none)"
        elif did_advance:
            wm_tag = f"{stored or '(none)'} → {new_wm}  [advanced]"
            wm_advanced.append(f"{media}: {stored or '(none)'} → {new_wm}")
        elif stored is not None:
            wm_tag = f"{new_wm}  [no change]"
        else:
            wm_tag = "(none)"

        pending_col = _ansi(str(still_pending), "1;33") if still_pending > 0 else _ansi("0", "2")
        print(f"  {media}: {total_local} local, {on_server} on server, {pending_col} pending")

        if did_advance and not args.dry_run:
            wm_colored = _ansi(wm_tag, "32")
        elif "[no change]" in wm_tag or wm_tag == "(none)":
            wm_colored = _ansi(wm_tag, "2")
        else:
            wm_colored = wm_tag
        print(f"    watermark:  {wm_colored}")

        if on_server:
            print(f"    confirmed:  {on_server:>5} files  {_date_range(confirmed_names)}")
        if still_pending:
            label = "to transfer" if args.dry_run else "pending"
            print(f"    {label}:    {still_pending:>5} files  {_date_range(pending_canon)}")
        if args.dry_run and pending_canon:
            for name in sorted(pending_canon):
                print(f"      + {name}")

        if still_pending:
            pending_by_type.append(f"{still_pending} {media}")

        behind_wm = {
            n for n in pending_canon if new_wm and (d := date_from_name(n)) and d <= new_wm
        }
        if behind_wm:
            warnings.append(
                f"{media}: {len(behind_wm)} pending file(s) are not in sync on server"
                f" — investigate the files listed above"
            )
        sidecar_behind_wm = {
            n for n in sidecar_blocked if new_wm and (d := date_from_name(n)) and d <= new_wm
        }
        if sidecar_behind_wm:
            warnings.append(
                f"{media}: {len(sidecar_behind_wm)} file(s) have .error.txt sidecars"
                f" at or behind the watermark — watermark has advanced past a broken file"
            )
        server_extra = media_names_of_kind(extra_names, kind)
        if server_extra:
            warnings.append(f"{media}: {len(server_extra)} file(s) on server not present locally")

        media_results[media] = {
            "local": total_local,
            "backed": on_server,
            "pending": still_pending,
            "wm_advanced": did_advance and not args.dry_run,
            "wm_is_none": new_wm is None,
            "regressed": regressed,
            "behind_wm_count": len(behind_wm),
            "sidecar_blocked_count": len(sidecar_blocked),
            "sidecar_behind_wm_count": len(sidecar_behind_wm),
            "server_extra_count": len(server_extra),
        }

    all_canonical = media_names_of_kind(pending_names, "JPG") | media_names_of_kind(
        pending_names, "MP4"
    )
    if pending_names - all_canonical:
        warnings.append(
            f"{len(pending_names - all_canonical)} non-media file(s) differ from server"
        )
    all_canonical_extra = media_names_of_kind(extra_names, "JPG") | media_names_of_kind(
        extra_names, "MP4"
    )
    extra_noncanon = extra_names - all_canonical_extra
    if extra_noncanon:
        warnings.append(f"{len(extra_noncanon)} non-media file(s) on server not present locally")

    if warnings:
        print(f"\n  {len(warnings)} warning(s):")
        for w in warnings:
            print(_ansi(f"    [!] {w}", "1;33"))

    summary_parts = []
    if wm_advanced:
        summary_parts.append("watermark advanced: " + ", ".join(wm_advanced))
    else:
        summary_parts.append("watermark unchanged")
    if pending_by_type:
        summary_parts.append(_ansi("pending: " + ", ".join(pending_by_type), "1;33"))
    else:
        summary_parts.append(_ansi("nothing pending", "32"))
    print("\n  Result: " + "  ·  ".join(summary_parts))

    if args.dry_run:
        print("  (dry-run — nothing transferred, watermark not saved)")

    return {
        "ok": True,
        "media": media_results,
        "warnings": warnings,
        "pending_by_type": pending_by_type,
        "wm_advanced": wm_advanced,
    }


@_handle_expected_camera_errors
def cmd_backup(args: argparse.Namespace) -> int:
    """Rsync local output → NAS, verify, advance backup watermark."""
    import shutil

    cfg = config.load_config()
    if not cfg.cameras:
        print("No cameras configured. Run `bushdump register` first.", file=sys.stderr)
        return 1

    if args.name:
        if args.name not in cfg.cameras:
            print(
                f"Unknown camera {args.name!r}. Configured: {', '.join(cfg.cameras) or '(none)'}",
                file=sys.stderr,
            )
            return 1
        cameras = [cfg.cameras[args.name]]
    else:
        cameras = list(cfg.cameras.values())

    base = (getattr(args, "to", None) or "").strip() or cfg.backup.target or ""
    if not base:
        print(
            "Error: no rsync target configured. Add a [backup] section to config or pass --to.",
            file=sys.stderr,
        )
        return 1

    rsync_bin = cfg.backup.rsync_bin
    if shutil.which(rsync_bin) is None:
        print(f"Error: rsync binary {rsync_bin!r} not found on PATH.", file=sys.stderr)
        return 1

    backups = config.load_backups()
    all_ok = True
    all_results: list[tuple[config.Camera, dict]] = []

    _DIV_W = 56
    for cam in cameras:
        header = f"── {cam.name} "
        header += "─" * max(0, _DIV_W - len(header))
        print(_ansi(header, "1"))

        src = str(cam.output_dir).rstrip("/") + "/"
        dst = base.rstrip("/") + "/" + cam.name + "/"

        result = _backup_one(cam, args, cfg, backups, rsync_bin, src, dst)
        all_results.append((cam, result))

        if result["ok"] and not args.dry_run:
            config.save_backups(backups)
        if not result["ok"]:
            all_ok = False

    if len(cameras) > 1:
        _print_backup_summary(all_results, args)

    return 0 if all_ok else 1


def _print_backup_summary(
    all_results: list[tuple[config.Camera, dict]],
    args: argparse.Namespace,
) -> None:
    """Print the multi-camera summary table."""
    DIV_W = 72
    media_types = list(args.media)
    name_w = max(len(cam.name) for cam, _ in all_results)

    # Measure column widths from actual data before printing anything.
    backed_w = max(
        len("backed"),
        max(
            (
                len(f"{mr.get('backed', 0)}/{mr.get('local', 0)}")
                for _, r in all_results
                for m in media_types
                for mr in [r["media"].get(m, {})]
            ),
            default=0,
        ),
    )
    pending_w = max(
        len("pending"),
        max(
            (
                len(str(r["media"].get(m, {}).get("pending", 0)))
                for _, r in all_results
                for m in media_types
            ),
            default=0,
        ),
    )
    # One media block: backed + 2sp + pending + space + flag(1). 2-space gap between blocks.
    block_w = backed_w + 2 + pending_w + 2

    header = "══ Summary "
    header += "═" * max(0, DIV_W - len(header))
    print(f"\n{_ansi(header, '1')}")

    prefix = " " * (name_w + 2)

    # Row 1: media type names centred over each block.
    row1 = prefix
    for i, m in enumerate(media_types):
        sep = "  " if i < len(media_types) - 1 else ""
        row1 += m.center(block_w) + sep
    print(row1.rstrip())

    # Row 2: column labels; ≡ marks the flag position after each pending column.
    row2 = prefix
    for i, _ in enumerate(media_types):
        sep = "  " if i < len(media_types) - 1 else ""
        row2 += "backed".rjust(backed_w) + "  " + "pending".rjust(pending_w) + " ≡" + sep
    row2 += "   Result"
    print(row2)

    def _media_flag(mr: dict) -> tuple[str, str]:
        """Return (symbol, ansi_code) status flag for one media column."""
        # Priority: red > yellow-! > yellow-~ > green > blank.
        if mr.get("local", 0) == 0 and mr.get("server_extra_count", 0) == 0:
            return " ", ""
        if (
            mr.get("behind_wm_count", 0) > 0
            or mr.get("sidecar_behind_wm_count", 0) > 0
            or mr.get("regressed", False)
        ):
            return "✗", "1;31"
        # Files exist on server but not locally — down to one copy.
        if mr.get("server_extra_count", 0) > 0:
            return "!", "1;33"
        # Pending/blocked but watermark is honest.
        if (
            mr.get("pending", 0) > 0
            or mr.get("sidecar_blocked_count", 0) > 0
            or (mr.get("local", 0) > 0 and mr.get("wm_is_none", False))
        ):
            return "~", "1;33"
        return "✓", "32"

    # Data rows — backed  pending flag; Result column at right edge.
    flags_used: set[str] = set()
    for cam, result in all_results:
        line = cam.name.ljust(name_w + 2)
        for i, media in enumerate(media_types):
            sep = "  " if i < len(media_types) - 1 else ""
            if not result["ok"]:
                line += "error".ljust(block_w) + sep
                flags_used.add("✗")
                continue
            mr = result["media"].get(media, {})
            backed = mr.get("backed", 0)
            total = mr.get("local", 0)
            pending = mr.get("pending", 0)
            backed_raw = f"{backed}/{total}"
            backed_plain = backed_raw.rjust(backed_w)
            backed_str = (
                " " * (backed_w - len(backed_raw)) + _ansi(backed_raw, "2")
                if backed == 0 and total == 0
                else backed_plain
            )
            flag_char, flag_code = _media_flag(mr)
            if flag_char not in (" ", "✓"):
                flags_used.add(flag_char)
            marker = _ansi(flag_char, flag_code) if flag_code else flag_char
            # Pad with plain spaces first so ANSI codes don't disturb width.
            p_num = str(pending)
            p_pad = " " * (pending_w - len(p_num))
            p_colored = p_pad + (_ansi(p_num, "1;33") if pending > 0 else _ansi(p_num, "2"))
            line += backed_str + "  " + p_colored + " " + marker + sep

        # Result column.
        line += "   "
        if not result["ok"]:
            line += _ansi("failed", "1;31")
        else:
            pending_by_type = result.get("pending_by_type", [])
            if pending_by_type:
                line += _ansi(", ".join(pending_by_type) + " pending", "1;33")
            else:
                line += _ansi("nothing pending", "32")
        print(line)

    # Legend: only show symbols that actually appeared in the table.
    _LEGEND = [
        ("~", "1;33", "files not yet on server (watermark held back)"),
        ("!", "1;33", "file on server not present locally — down to one copy"),
        ("✗", "1;31", "watermark inconsistency — do not prune"),
    ]
    if flags_used:
        print()
        for flag, code, meaning in _LEGEND:
            if flag in flags_used:
                print(f"  {_ansi(flag, code)}  {meaning}")


@_handle_expected_camera_errors
def cmd_prune(args: argparse.Namespace) -> int:
    """List or delete old backed-up files from the camera SD card."""
    from bushdump.camera import CameraClient
    from bushdump.prune import PruneVerdict, classify_for_prune, cutoffs_by_media, scan_local_dir

    cam = _resolve_camera(args.name)
    if cam is None:
        return 1

    cam_backups = config.load_backups().get(args.name, {})

    try:
        cutoffs = cutoffs_by_media(args.media, cam_backups, args.before)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    if not cutoffs:
        print(
            "Error: no backup watermark found for this camera — run `bushdump backup` first, "
            "or pass --before DATE explicitly.",
            file=sys.stderr,
        )
        return 1

    _wake_join(cam, joined=args.joined, strict=True)

    with CameraClient(cam.camera_host) as client:
        print("Waiting for camera to respond...")
        if not client.wait_until_ready():
            print("Camera did not respond over HTTP — wrong network?", file=sys.stderr)
            return 1
        print("Camera ready.")
        _cache_identity(client, args.name)
        print("Listing files...")
        all_files = client.list_all_files()

        local = scan_local_dir(cam.output_dir)

        print(
            _ansi(
                "⚠  The following files will be permanently deleted from the SD card "
                "if you confirm below.",
                "1;33",
            )
        )

        all_verdicts: list[PruneVerdict] = []
        total_deletable = 0
        total_skipped = 0
        outside_range: dict[str, int] = {}
        total_bytes = 0
        delete_dates: list[str] = []

        for media, cutoff in cutoffs.items():
            type_code = _MEDIA_TYPE_CODE[media]
            files = [f for f in all_files if f.type == type_code]
            backup_watermark = cam_backups.get(media)
            verdicts = classify_for_prune(
                files,
                local=local,
                backup_watermark=backup_watermark,
                cutoff_date=cutoff,
            )
            all_verdicts.extend(verdicts)
            for v in verdicts:
                if v.file.date >= cutoff:
                    outside_range[media] = outside_range.get(media, 0) + 1
                    continue
                size_kb = v.file.size // 1024
                if v.deletable:
                    print(f"  DELETE  {v.file.name}  {v.file.date}  {size_kb:>8} KB")
                    total_deletable += 1
                    total_bytes += v.file.size
                    delete_dates.append(v.file.date)
                else:
                    print(f"  SKIP: {v.reason:<40}  {v.file.name}")
                    total_skipped += 1

        size_mb = total_bytes / 1_000_000
        date_range_str = (
            f"{min(delete_dates)[:10]} → {max(delete_dates)[:10]}" if delete_dates else "—"
        )
        print(f"\n  delete range:  {date_range_str}")
        print(
            f"  in range:      {total_deletable} to delete, {total_skipped} skipped, "
            f"{size_mb:.1f} MB"
        )
        newer_than = ", ".join(
            f"{outside_range.get(m, 0)} {m} newer than {c[:10]}" for m, c in cutoffs.items()
        )
        print(f"  outside range: {newer_than} — not considered")
        for media in args.media:
            if media not in cutoffs:
                print(f"  {media}: no backup watermark yet — not considered")

        if not sys.stdin.isatty():
            print("Non-interactive — showing plan only. Run in a terminal to confirm and delete.")
            return 0

        if total_deletable == 0:
            print("Nothing to delete.")
            return 0

        token = f"DELETE {total_deletable}"
        print(
            f"\nPermanently delete {total_deletable} files ({size_mb:.1f} MB) from "
            f"{args.name}'s SD card — cannot be undone."
        )

        # Send keepalives in background so the camera doesn't sleep while
        # the user reads the plan and types the confirmation token.
        stop_keepalive = threading.Event()

        def _keepalive_loop() -> None:
            while not stop_keepalive.wait(timeout=10):
                client.keep_alive()

        threading.Thread(target=_keepalive_loop, daemon=True).start()
        try:
            while True:
                try:
                    answer = input(f"Type  {token}  to proceed (Ctrl+C to cancel): ")
                except (EOFError, KeyboardInterrupt):
                    print("\nCancelled.")
                    return 0
                if answer.strip() == token:
                    break
                print(f"Token mismatch — got {answer.strip()!r}, expected {token!r}. Try again.")
        finally:
            stop_keepalive.set()

        deleted = 0
        last_alive = time.monotonic()
        delete_failed = False
        for v in all_verdicts:
            if not v.deletable:
                continue
            now = time.monotonic()
            if now - last_alive > 10:
                client.keep_alive()
                last_alive = now
            try:
                client.delete(v.file)
                print(f"deleted {v.file.name}")
                deleted += 1
            except Exception as e:
                print(f"Error deleting {v.file.name}: {e}", file=sys.stderr)
                print(f"Stopped after {deleted}/{total_deletable} deletions.", file=sys.stderr)
                delete_failed = True
                break

        if delete_failed:
            return 1

    return 0


def cmd_completions(args: argparse.Namespace) -> int:
    print(argcomplete.shellcode([args._prog], shell=args.shell), end="")
    return 0


def _add_joined_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--joined",
        action="store_true",
        help="you are already on the camera's WiFi — skip the BLE wake and the join",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bushdump",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="""
  Setup:
    cameras, cams     list configured cameras
    register, reg     register a new camera (guided)
    helper            install or check the app that reads WiFi network names
    identify          record a camera network's id, for when the helper is absent
    completions       print a shell completion script

  Sync:
    ls                list files on the camera (* = would be downloaded)
    sync, s           download new files from nearby cameras

  Inspect and Troubleshoot:
    ble               scan for nearby BLE devices
    wifi              scan for nearby WiFi networks
    wake, w           wake a camera's WiFi over BLE
    sleep             turn off the WiFi of the camera you are on
    stats, st         show battery, SD usage, and file counts
    settings          show current camera settings (read-only)
    clock             show raw camera clock response; optionally sync to UTC
    keepalive, ka     keep the camera's WiFi alive (Ctrl+C to stop)

  Maintenance (SD card):
    backup            rsync local output to NAS; advance backup watermark
    prune             delete old backed-up files from the camera SD card
""",
        usage="%(prog)s [--version] <command> ...",
        add_help=False,
    )
    parser.add_argument(
        "-h",
        "--help",
        action="help",
        default=argparse.SUPPRESS,
        help="show this message and exit; use after a command for command-specific help and usage",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>", help=argparse.SUPPRESS)

    p_cameras = sub.add_parser("cameras", aliases=["cams"], help="list configured cameras")
    p_cameras.set_defaults(func=cmd_cameras)

    p_ble = sub.add_parser("ble", help="scan for nearby BLE devices (read-only)")
    p_ble.add_argument("--timeout", type=float, default=10.0, help="BLE watch seconds")
    p_ble.set_defaults(func=cmd_ble)

    p_wifi = sub.add_parser("wifi", help="scan for nearby WiFi networks (read-only)")
    p_wifi.add_argument(
        "--timeout",
        type=float,
        default=None,
        help="WiFi watch seconds (default: 8)",
    )
    p_wifi.set_defaults(func=cmd_wifi)

    p_wake = sub.add_parser("wake", aliases=["w"], help="wake a camera's WiFi over BLE")
    p_wake.add_argument("name", help="camera name (from `bd cameras`)")
    p_wake.set_defaults(func=cmd_wake)

    p_sleep = sub.add_parser("sleep", help="turn off the WiFi of the camera you are on")
    p_sleep.add_argument(
        "name", nargs="?", help="camera name (default: the one whose network this Mac is on)"
    )
    p_sleep.set_defaults(func=cmd_sleep)

    p_helper = sub.add_parser(
        "helper",
        help="install or check the app that reads WiFi network names (macOS 26+)",
    )
    p_helper.add_argument("action", choices=["install", "status"])
    p_helper.set_defaults(func=cmd_helper)

    p_identify = sub.add_parser(
        "identify",
        help="record a camera network's ProfileID, to recognise it without the helper app",
    )
    p_identify.add_argument("name", help="camera name (from `bd cameras`)")
    p_identify.set_defaults(func=cmd_identify)

    p_stats = sub.add_parser(
        "stats",
        aliases=["st"],
        help="show battery, SD usage, and file counts for a camera",
    )
    p_stats.add_argument("name", help="camera name (from `bd cameras`)")
    _add_joined_flag(p_stats)
    p_stats.set_defaults(func=cmd_stats)

    p_settings = sub.add_parser(
        "settings",
        help="show current camera settings (read-only)",
    )
    p_settings.add_argument("name", help="camera name (from `bd cameras`)")
    _add_joined_flag(p_settings)
    p_settings.set_defaults(func=cmd_settings)

    p_clock = sub.add_parser(
        "clock",
        help="show raw camera clock response; optionally sync to UTC",
    )
    p_clock.add_argument("name", help="camera name (from `bd cameras`)")
    _add_joined_flag(p_clock)
    p_clock.add_argument(
        "--sync",
        action="store_true",
        help="set camera clock to current UTC, show before/after response",
    )
    p_clock.set_defaults(func=cmd_clock)

    p_ls = sub.add_parser("ls", help="list files on the camera (* = would be downloaded)")
    p_ls.add_argument("name", help="camera name (from `bd cameras`)")
    _add_joined_flag(p_ls)
    p_ls.set_defaults(func=cmd_ls)

    p_keepalive = sub.add_parser(
        "keepalive",
        aliases=["ka"],
        help="keep the camera's WiFi alive (Ctrl+C to stop)",
    )
    p_keepalive.add_argument("name", help="camera name (from `bd cameras`)")
    _add_joined_flag(p_keepalive)
    p_keepalive.add_argument(
        "--interval",
        type=float,
        default=10.0,
        help="seconds between pings (default: 10)",
    )
    p_keepalive.set_defaults(func=cmd_keepalive)

    p_register = sub.add_parser(
        "register",
        aliases=["reg"],
        help="register a new camera (guided; pick from live BLE+WiFi lists)",
    )
    p_register.add_argument("--timeout", type=float, default=10.0, help="BLE watch seconds")
    p_register.add_argument("--wifi-timeout", type=float, default=8.0, help="WiFi watch seconds")
    p_register.set_defaults(func=cmd_register)

    p_sync = sub.add_parser("sync", aliases=["s"], help="download new files from nearby cameras")
    p_sync.add_argument("name", nargs="?", help="sync only this camera (default: all nearby)")
    _add_joined_flag(p_sync)
    p_sync.add_argument(
        "--manual-wifi",
        action="store_true",
        help="skip BLE+auto-join; prompt you to join each AP yourself",
    )
    p_sync.add_argument(
        "--power-off",
        action="store_true",
        help="power each camera's WiFi off when done (default: leave it up for the next command)",
    )
    p_sync.add_argument(
        "--scan-timeout",
        type=float,
        default=8.0,
        help="seconds to scan for nearby cameras (default: 8)",
    )
    p_sync.add_argument(
        "--log",
        nargs="?",
        const="auto",
        default=None,
        metavar="FILE",
        help="tee output to a log file (auto-named under ~/.config/bushdump/logs/ if omitted)",
    )
    p_sync.add_argument(
        "--verbose",
        action="store_true",
        help="show extra detail on stdout (keep-alive, etc.); always included in log",
    )
    p_sync.add_argument(
        "--retry",
        action="store_true",
        help="re-download files that previously failed validation (.error.txt sidecars)",
    )
    p_sync.set_defaults(func=cmd_sync)

    p_backup = sub.add_parser(
        "backup",
        help="rsync local output to NAS; advance backup watermark",
    )
    p_backup.add_argument(
        "name", nargs="?", default=None, help="camera name (default: all cameras)"
    )
    p_backup.add_argument(
        "--to",
        dest="to",
        default="",
        metavar="BASE",
        help="rsync base target (overrides config [backup] target); "
        "camera name is appended automatically",
    )
    p_backup.add_argument(
        "--checksum",
        action="store_true",
        help="use rsync -c for byte-level verify (slower)",
    )
    p_backup.add_argument(
        "--verbose",
        action="store_true",
        help="show rsync output during transfer and verify",
    )
    p_backup.add_argument(
        "--dry-run",
        action="store_true",
        help="skip transfer; show what would be synced without advancing the watermark",
    )
    p_backup.add_argument(
        "--verify-only",
        "-v",
        action="store_true",
        help="skip transfer; re-verify and advance watermark",
    )
    p_backup.add_argument(
        "--media",
        nargs="*",
        choices=MEDIA_TYPES,
        default=list(MEDIA_TYPES),
        metavar="TYPE",
        help="media types to process (Photo, Video; default: both)",
    )
    p_backup.set_defaults(func=cmd_backup)

    p_prune = sub.add_parser(
        "prune",
        help="delete old backed-up files from the camera SD card (shows plan, then prompts)",
    )
    p_prune.add_argument("name", help="camera name (from `bd cameras`)")
    _add_joined_flag(p_prune)
    p_prune.add_argument(
        "--before",
        default=None,
        metavar="DATE",
        help="delete files with date before this (YYYY-MM-DD or YYYY-MM-DD HH:MM:SS); "
        "defaults to the backup watermark",
    )
    p_prune.add_argument(
        "--media",
        nargs="*",
        choices=MEDIA_TYPES,
        default=list(MEDIA_TYPES),
        metavar="TYPE",
        help="media types to process (Photo, Video; default: both)",
    )
    p_prune.set_defaults(func=cmd_prune)

    p_completions = sub.add_parser("completions", help="print shell completion script")
    p_completions.add_argument("shell", choices=["zsh", "bash", "fish"])
    p_completions.set_defaults(func=cmd_completions, _prog=parser.prog)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    argcomplete.autocomplete(parser)
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 1
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    except FileNotFoundError as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
