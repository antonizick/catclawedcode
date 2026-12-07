#!/usr/bin/env python3
"""
catlock - grab a keyboard device exclusively and pass every event through
to a virtual keyboard unchanged, EXCEPT while "locked", during which all
key events from that device are swallowed. The same key combination,
held for a configurable duration, toggles between locked and unlocked.
Optionally grabs a trackpad/touchpad device the same way, so it locks and
unlocks in lockstep with the keyboard - a cat that lands on the keyboard
usually lands on the trackpad too.

Why a passthrough proxy instead of just disabling the device: once a
device is exclusively grabbed, the compositor (Hyprland, X11, whatever)
never sees its raw events again - only what this script re-emits on the
virtual device. That means the lock/unlock hotkey has to be recognized
here, inside this process, not as a compositor-level keybind.
"""
from __future__ import annotations

import argparse
import logging
import select
import signal
import sys
import time
from pathlib import Path
from typing import Optional

try:
    import evdev
    from evdev import UInput, ecodes
except ImportError:
    sys.exit(
        "error: the 'evdev' package is required.\n"
        "       pip install -r requirements.txt"
    )

try:
    import yaml
except ImportError:
    yaml = None

REPO_DIR = Path(__file__).resolve().parent

DEFAULT_CONFIG = {
    "device_paths": None,
    "device_path": None,
    "device_name": "AT Translated Set 2 keyboard",
    "lock_keys": ["KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_L"],
    "unlock_keys": ["KEY_LEFTCTRL", "KEY_LEFTALT", "KEY_L"],
    "hold_seconds": 1.5,
    "notify": True,
    "sound": True,
    "lock_sound_file": "sounds/meow.wav",
    "unlock_sound_file": "sounds/meow2.wav",
    "sound_file": "sounds/meow.wav",
    "log_file": None,
    # Trackpad locking is optional and off by default until configured:
    # unlike the keyboard, there's no safe universal device_name fallback
    # to guess at (see README). Set trackpad_device_path or
    # trackpad_device_name (--identify works for this too - just click the
    # trackpad instead of typing) to enable it.
    "lock_trackpad": True,
    "trackpad_device_path": None,
    "trackpad_device_name": None,
}

# Virtual devices this script itself creates. Anything named like this is
# CatLock's own passthrough output, never a real physical device - excluded
# from --identify's candidate list so typing/clicking during identification
# can't be mistaken for "seeing" its own re-emitted events.
VIRTUAL_DEVICE_PREFIX = "catlock-virtual-"

# Tried in this order; the first one found on PATH is used for the whole run.
SOUND_PLAYERS = [
    ["pw-play"],
    ["paplay"],
    ["aplay", "-q"],
    ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet"],
]

log = logging.getLogger("catlock")


def load_config(path: Optional[Path]) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if path is None:
        return cfg
    if not path.exists():
        log.warning("config file %s not found, using built-in defaults", path)
        return cfg
    if yaml is None:
        sys.exit("error: pyyaml is required to read a config file (pip install pyyaml)")
    with path.open() as f:
        user_cfg = yaml.safe_load(f) or {}
    cfg.update(user_cfg)
    return cfg


def resolve_keys(names: list[str]) -> set[int]:
    codes = set()
    for name in names:
        code = getattr(ecodes, name, None)
        if code is None:
            sys.exit(f"error: unknown key name '{name}' (see evdev.ecodes)")
        codes.add(code)
    return codes


def find_device_by_path(device_path: str) -> Optional[evdev.InputDevice]:
    # Resolves /dev/input/by-id/... or /dev/input/by-path/... symlinks to
    # the current eventN node. Use this when device_name is ambiguous -
    # e.g. some keyboards (composite USB HID devices especially) expose
    # several /dev/input/eventN nodes sharing the exact same name, only
    # one of which actually carries real keystrokes.
    resolved = Path(device_path).resolve()
    if not resolved.exists():
        return None
    return evdev.InputDevice(str(resolved))


def find_device(name_substring: str) -> Optional[evdev.InputDevice]:
    needle = name_substring.lower()
    for path in evdev.list_devices():
        dev = evdev.InputDevice(path)
        if needle in dev.name.lower():
            return dev
    return None


def list_devices() -> None:
    paths = evdev.list_devices()
    if not paths:
        print(
            "No accessible input devices found. python-evdev silently skips\n"
            "devices it can't open, so this usually means your user isn't in\n"
            "the 'input' group yet (check with 'id -nG'). See the README's\n"
            "'Permissions' section, or run install.sh."
        )
        return
    print(f"{'path':<20} {'name':<40} phys")
    for path in paths:
        dev = evdev.InputDevice(path)
        print(f"{dev.path:<20} {dev.name:<40} {dev.phys}")
    names = [evdev.InputDevice(p).name for p in paths]
    if len(names) != len(set(names)):
        print(
            "\nNote: some names above are duplicated - this happens with "
            "composite USB keyboards (e.g. gaming keyboards) that expose "
            "several /dev/input/eventN nodes under the same name, only one "
            "of which usually carries real keystrokes. device_name matching "
            "can't disambiguate those; run 'catlock.py --identify' instead "
            "to find out exactly which node your keystrokes come through."
        )


def find_by_id_symlink(event_path: str) -> Optional[str]:
    by_id_dir = Path("/dev/input/by-id")
    if not by_id_dir.is_dir():
        return None
    target = Path(event_path).resolve()
    for link in by_id_dir.iterdir():
        try:
            if link.resolve() == target:
                return str(link)
        except OSError:
            continue
    return None


def identify_devices(duration: float) -> None:
    paths = evdev.list_devices()
    if not paths:
        print(
            "No accessible input devices found. See the README's "
            "'Permissions' section, or run install.sh."
        )
        return
    devices = [evdev.InputDevice(p) for p in paths]
    # If catlock is already running against some other device, exclude its
    # own virtual output(s) - they'll otherwise show up as "seeing" whatever
    # you type/click, which is a red herring, not the real physical device.
    devices = [d for d in devices if not d.name.startswith(VIRTUAL_DEVICE_PREFIX)]
    by_fd = {d.fd: d for d in devices}

    print(f"Watching {len(devices)} input devices for {duration:.0f}s.")
    print("Type on the keyboard (or click the trackpad) you want catlock to grab, right now.")
    print("(Ctrl+C here stops early once you've typed/clicked enough.)\n")

    seen: dict[str, evdev.InputDevice] = {}
    deadline = time.monotonic() + duration
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select(list(by_fd), [], [], 0.5)
            for fd in ready:
                dev = by_fd[fd]
                try:
                    for event in dev.read():
                        if event.type == ecodes.EV_KEY:
                            seen[dev.path] = dev
                except (OSError, BlockingIOError):
                    pass
    except KeyboardInterrupt:
        pass

    if not seen:
        print("No key activity seen on any device - did you type during the window?")
        return

    print("Device(s) that saw key activity:")
    for path, dev in seen.items():
        print(f"\n  {path}")
        print(f"    name: {dev.name!r}")
        print(f"    phys: {dev.phys}")
        by_id = find_by_id_symlink(path)
        if by_id:
            print(f"    stable by-id path: {by_id}")
            print(f'    -> config.yaml: device_path (or trackpad_device_path): "{by_id}"')
        else:
            print(
                f'    -> config.yaml: device_name (or trackpad_device_name): "{dev.name}"  '
                "(no by-id symlink found - double check --list-devices "
                "doesn't show this name more than once before relying on "
                "name matching)"
            )


def notify(summary: str, body: str) -> None:
    import shutil
    import subprocess

    if shutil.which("notify-send") is None:
        return
    try:
        subprocess.run(
            ["notify-send", "--urgency=low", "--app-name=catlock", summary, body],
            check=False,
            timeout=2,
        )
    except Exception as exc:  # notifications are best-effort, never fatal
        log.debug("notify-send failed (non-fatal): %s", exc)


def find_sound_player() -> Optional[list[str]]:
    import shutil

    for cmd in SOUND_PLAYERS:
        if shutil.which(cmd[0]) is not None:
            return cmd
    return None


def resolve_sound_path(sound_file: str) -> Path:
    p = Path(sound_file)
    return p if p.is_absolute() else (REPO_DIR / p)


def play_sound(player_cmd: list[str], sound_path: Path) -> None:
    import subprocess

    if not sound_path.exists():
        log.warning("sound file %s not found, skipping playback", sound_path)
        return
    try:
        # Fire-and-forget: never let audio playback block or delay the
        # lock/unlock toggle itself.
        subprocess.Popen(
            [*player_cmd, str(sound_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:  # sound is best-effort, never fatal
        log.debug("sound playback failed (non-fatal): %s", exc)


class DeviceProxy:
    """Grabs one evdev device exclusively and re-emits its events, unchanged,
    on a virtual clone it creates via uinput - except while `locked`, when
    events are swallowed instead. Used for both the keyboard (which also
    detects the lock/unlock combo - see CatLock below) and, optionally, the
    trackpad (which has no combo logic of its own; CatLock just calls
    set_locked() on it in lockstep with the keyboard)."""

    def __init__(self, label: str, device: evdev.InputDevice, virtual_name: str):
        self.label = label
        self.device = device
        self.pressed: set[int] = set()
        self.locked = False
        self.suppress_until_clear = False
        self.ui = UInput.from_device(device, name=virtual_name)

    def grab(self) -> None:
        self.device.grab()
        log.info(
            "grabbed %s '%s' (%s) exclusively; forwarding via virtual device %s",
            self.label,
            self.device.name,
            self.device.path,
            self.ui.device.path,
        )

    def close(self) -> None:
        log.info(
            "shutting down: releasing grab on %s (%s) and destroying its virtual device",
            self.label,
            self.device.path,
        )
        try:
            self.device.ungrab()
        except OSError as exc:
            log.warning("ungrab failed for %s (device may already be gone): %s", self.label, exc)
        try:
            self.ui.close()
        except Exception as exc:
            log.warning("closing virtual device for %s failed: %s", self.label, exc)

    def _release_all_on_virtual_device(self) -> None:
        # Reset the virtual device's key/button state so nothing reads as
        # "stuck down" once we stop forwarding real events for it.
        for code in list(self.pressed):
            self.ui.write(ecodes.EV_KEY, code, 0)
        self.ui.syn()

    def set_locked(self, locked: bool) -> None:
        self.locked = locked
        if locked:
            self._release_all_on_virtual_device()
            self.suppress_until_clear = False
        else:
            # Don't resume forwarding until any physically-held keys/
            # buttons are all released, so we never emit an "up" with no
            # matching "down" on the virtual device.
            self.suppress_until_clear = True

    def handle_event(self, event) -> None:
        if event.type == ecodes.EV_KEY and event.value in (0, 1):
            if event.value == 1:
                self.pressed.add(event.code)
            else:
                self.pressed.discard(event.code)

            log.debug(
                "%s: key %s %s -> pressed=%s",
                self.label,
                ecodes.KEY.get(event.code, event.code),
                "down" if event.value == 1 else "up",
                sorted(ecodes.KEY.get(c, c) for c in self.pressed),
            )

            if self.suppress_until_clear and not self.pressed:
                self.suppress_until_clear = False
                log.debug("%s: fully released, resuming normal forwarding", self.label)

        if self.locked or self.suppress_until_clear:
            log.debug("%s: swallowed event while locked: %r", self.label, event)
            return

        self.ui.write_event(event)


class KeyboardSpec:
    """One configured keyboard: a by-id path (preferred) or a name substring.
    Kept separately from the open device so a keyboard that is unplugged, or
    absent at startup, can be found and grabbed again when it shows up."""

    def __init__(self, path: Optional[str] = None, name: Optional[str] = None):
        self.path = path
        self.name = name

    def __str__(self) -> str:
        return self.path if self.path else f"name~'{self.name}'"

    def open(self) -> Optional[evdev.InputDevice]:
        if self.path:
            return find_device_by_path(self.path)
        return find_device(self.name)


def keyboard_specs_from_config(cfg: dict) -> list[KeyboardSpec]:
    # device_paths (a list) wins; then device_path (a string, or a list for
    # convenience); then device_name as the single-keyboard fallback.
    paths = cfg.get("device_paths") or cfg.get("device_path")
    if isinstance(paths, str):
        paths = [paths]
    if paths:
        return [KeyboardSpec(path=p) for p in paths]
    return [KeyboardSpec(name=cfg["device_name"])]


# How often (seconds) to look for configured keyboards that aren't attached:
# unplugged, or not present when catlock started.
RESCAN_SECONDS = 2.0


class CatLock:
    def __init__(
        self,
        keyboard_specs: list[KeyboardSpec],
        lock_keys: set[int],
        unlock_keys: set[int],
        hold_seconds: float,
        do_notify: bool,
        sound_player: Optional[list[str]] = None,
        lock_sound_path: Optional[Path] = None,
        unlock_sound_path: Optional[Path] = None,
        trackpad: Optional[DeviceProxy] = None,
    ):
        self.keyboard_specs = keyboard_specs
        # Index into keyboard_specs -> attached proxy. A spec missing from
        # here is currently unplugged/absent and is retried every
        # RESCAN_SECONDS.
        self.keyboards: dict[int, DeviceProxy] = {}
        self.trackpad = trackpad
        self.lock_keys = lock_keys
        self.unlock_keys = unlock_keys
        self.hold_seconds = hold_seconds
        self.do_notify = do_notify
        self.sound_player = sound_player
        self.lock_sound_path = lock_sound_path
        self.unlock_sound_path = unlock_sound_path

        self.locked = False
        self.combo_since: Optional[float] = None
        self._last_rescan = 0.0
        # Specs we've already warned about being absent, so a keyboard that
        # stays unplugged doesn't log a warning every RESCAN_SECONDS.
        self._warned_absent: set[int] = set()

    def _virtual_name(self, idx: int) -> str:
        return "catlock-virtual-kbd" if idx == 0 else f"catlock-virtual-kbd-{idx + 1}"

    def _attach_keyboard(self, idx: int) -> bool:
        spec = self.keyboard_specs[idx]
        try:
            device = spec.open()
        except OSError as exc:
            # e.g. a just-plugged device whose udev permissions aren't set
            # yet; the next rescan will try again.
            log.debug("keyboard %s not openable yet: %s", spec, exc)
            return False
        if device is None:
            if idx not in self._warned_absent:
                log.warning("keyboard %s not present; will grab it when it appears", spec)
                self._warned_absent.add(idx)
            return False
        attached_paths = {kb.device.path for kb in self.keyboards.values()}
        if device.path in attached_paths:
            log.warning("keyboard %s is the same device (%s) as another entry; skipping", spec, device.path)
            device.close()
            self._warned_absent.add(idx)
            return False
        proxy = DeviceProxy(f"keyboard[{idx}]", device, virtual_name=self._virtual_name(idx))
        try:
            proxy.grab()
        except OSError:
            proxy.ui.close()
            device.close()
            raise
        # Join the current state directly; no held keys to wait out.
        proxy.locked = self.locked
        self.keyboards[idx] = proxy
        self._warned_absent.discard(idx)
        return True

    def _detach(self, proxy: DeviceProxy, exc: OSError) -> None:
        log.warning("%s (%s) went away: %s; releasing it", proxy.label, proxy.device.path, exc)
        # The device is gone, so there's no grab left to release: just
        # destroy its virtual clone and drop the dead file descriptor.
        for closer in (proxy.ui.close, proxy.device.close):
            try:
                closer()
            except Exception:
                pass

    def attach_initial(self) -> int:
        for idx in range(len(self.keyboard_specs)):
            self._attach_keyboard(idx)
        self._last_rescan = time.monotonic()
        return len(self.keyboards)

    def _rescan(self) -> None:
        now = time.monotonic()
        if now - self._last_rescan < RESCAN_SECONDS:
            return
        self._last_rescan = now
        for idx in range(len(self.keyboard_specs)):
            if idx in self.keyboards:
                continue
            try:
                if self._attach_keyboard(idx):
                    log.info("keyboard %s attached (catlock is %s)", self.keyboard_specs[idx],
                             "LOCKED" if self.locked else "unlocked")
            except OSError as exc:
                log.debug("could not grab keyboard %s yet: %s", self.keyboard_specs[idx], exc)

    def close(self) -> None:
        for proxy in self.keyboards.values():
            proxy.close()
        self.keyboards.clear()
        if self.trackpad is not None:
            self.trackpad.close()

    def run(self) -> None:
        if self.trackpad is not None:
            self.trackpad.grab()
        log.info(
            "lock combo=%s unlock combo=%s hold=%.2fs",
            sorted(ecodes.KEY[c] for c in self.lock_keys),
            sorted(ecodes.KEY[c] for c in self.unlock_keys),
            self.hold_seconds,
        )
        try:
            # A plain `for event in device.read_loop()` only re-evaluates
            # anything when a new event arrives - if you hold the combo
            # perfectly still, no further key events fire and the "held
            # long enough" check never gets a chance to re-run. Polling
            # with a short timeout lets us check elapsed hold time on a
            # steady cadence regardless of whether new events show up.
            while True:
                by_fd = {kb.device.fd: (idx, kb) for idx, kb in self.keyboards.items()}
                fds = list(by_fd)
                if self.trackpad is not None:
                    fds.append(self.trackpad.device.fd)
                ready, _, _ = select.select(fds, [], [], 0.1)
                for fd in ready:
                    if fd in by_fd:
                        idx, kb = by_fd[fd]
                        try:
                            for event in kb.device.read():
                                self._handle_keyboard_event(kb, event)
                        except OSError as exc:
                            # Unplugged (ENODEV). Drop it and keep running on
                            # the others; _rescan grabs it again on replug.
                            self._detach(kb, exc)
                            del self.keyboards[idx]
                            self.combo_since = None
                    elif self.trackpad is not None and fd == self.trackpad.device.fd:
                        try:
                            for event in self.trackpad.device.read():
                                self.trackpad.handle_event(event)
                        except OSError as exc:
                            self._detach(self.trackpad, exc)
                            self.trackpad = None
                self._check_combo_timeout()
                self._rescan()
        finally:
            self.close()

    def _handle_keyboard_event(self, kb: DeviceProxy, event) -> None:
        kb.handle_event(event)

        if event.type == ecodes.EV_KEY and event.value in (0, 1):
            # The combo must be held on one keyboard; keys aren't pooled
            # across keyboards (a cat on one plus a stray key on the other
            # shouldn't add up to the combo).
            target = self.unlock_keys if self.locked else self.lock_keys
            held = bool(target) and any(
                target.issubset(k.pressed) for k in self.keyboards.values()
            )
            if held:
                if self.combo_since is None:
                    self.combo_since = time.monotonic()
                    # hold_seconds=0 means fire immediately on press rather
                    # than waiting for the next timer poll.
                    self._check_combo_timeout()
            else:
                self.combo_since = None

    def _check_combo_timeout(self) -> None:
        if self.combo_since is None:
            return
        if time.monotonic() - self.combo_since >= self.hold_seconds:
            self._toggle()
            self.combo_since = None

    def _toggle(self) -> None:
        locked = not self.locked
        self.locked = locked
        state = "LOCKED" if locked else "unlocked"
        reason = f"combo held for >= {self.hold_seconds:.2f}s"
        n = len(self.keyboards)
        what = "keyboard" if n == 1 else f"{n} keyboards"
        if self.trackpad is not None:
            what += " + trackpad"
        log.info("%s %s (%s)", what, state, reason)

        for kb in self.keyboards.values():
            kb.set_locked(locked)
        if self.trackpad is not None:
            self.trackpad.set_locked(locked)

        if self.do_notify:
            notify("catlock", f"{what.capitalize()} {state.lower()}")

        if self.sound_player:
            sound_path = self.lock_sound_path if locked else self.unlock_sound_path
            if sound_path:
                play_sound(self.sound_player, sound_path)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", type=Path, default=None, help="path to config.yaml")
    p.add_argument("--list-devices", action="store_true", help="list input devices and exit")
    p.add_argument(
        "--identify",
        action="store_true",
        help="watch all input devices and report which one you type on, then exit",
    )
    p.add_argument(
        "--identify-seconds",
        type=float,
        default=10.0,
        help="how long --identify watches for (default: 10s)",
    )
    p.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    return p


def main() -> None:
    args = build_arg_parser().parse_args()

    if args.list_devices:
        list_devices()
        return

    if args.identify:
        identify_devices(args.identify_seconds)
        return

    cfg = load_config(args.config)

    handlers = [logging.StreamHandler()]
    if cfg.get("log_file"):
        handlers.append(logging.FileHandler(cfg["log_file"]))
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=handlers,
    )

    log.info("starting catlock with config: %s", {k: v for k, v in cfg.items()})

    keyboard_specs = keyboard_specs_from_config(cfg)

    trackpad_device = None
    if cfg.get("lock_trackpad"):
        if cfg.get("trackpad_device_path"):
            trackpad_device = find_device_by_path(cfg["trackpad_device_path"])
            if trackpad_device is None:
                log.warning(
                    "trackpad_device_path '%s' does not resolve to an existing "
                    "device; continuing with trackpad locking disabled for this run.",
                    cfg["trackpad_device_path"],
                )
        elif cfg.get("trackpad_device_name"):
            trackpad_device = find_device(cfg["trackpad_device_name"])
            if trackpad_device is None:
                log.warning(
                    "no input device matched trackpad_device_name substring '%s'; "
                    "continuing with trackpad locking disabled for this run.",
                    cfg["trackpad_device_name"],
                )
        else:
            log.warning(
                "lock_trackpad is enabled but neither trackpad_device_path nor "
                "trackpad_device_name is set; continuing with trackpad locking "
                "disabled for this run. Run 'python3 catlock.py --identify' and "
                "click your trackpad during the window to find the right value."
            )

    lock_keys = resolve_keys(cfg["lock_keys"])
    unlock_keys = resolve_keys(cfg["unlock_keys"])

    sound_player = None
    lock_sound_path = None
    unlock_sound_path = None
    if cfg.get("sound"):
        sound_player = find_sound_player()
        lock_sound_path = resolve_sound_path(cfg["lock_sound_file"])
        unlock_sound_path = resolve_sound_path(cfg["unlock_sound_file"])
        if sound_player is None:
            log.warning(
                "sound is enabled but no player found (tried: %s); "
                "install one of pipewire, pulseaudio-utils, alsa-utils, or ffmpeg",
                ", ".join(cmd[0] for cmd in SOUND_PLAYERS),
            )
        elif not lock_sound_path.exists() or not unlock_sound_path.exists():
            if not lock_sound_path.exists():
                log.warning("sound is enabled but lock_sound_file %s does not exist", lock_sound_path)
            if not unlock_sound_path.exists():
                log.warning("sound is enabled but unlock_sound_file %s does not exist", unlock_sound_path)
        else:
            log.info(
                "sound enabled via '%s', lock=%s, unlock=%s",
                sound_player[0],
                lock_sound_path,
                unlock_sound_path,
            )

    trackpad_proxy = (
        DeviceProxy("trackpad", trackpad_device, virtual_name="catlock-virtual-trackpad")
        if trackpad_device is not None
        else None
    )

    catlock = CatLock(
        keyboard_specs=keyboard_specs,
        lock_keys=lock_keys,
        unlock_keys=unlock_keys,
        hold_seconds=float(cfg["hold_seconds"]),
        do_notify=bool(cfg["notify"]),
        sound_player=sound_player,
        lock_sound_path=lock_sound_path,
        unlock_sound_path=unlock_sound_path,
        trackpad=trackpad_proxy,
    )

    def _handle_signal(signum, _frame):
        log.info("received signal %s, shutting down", signal.Signals(signum).name)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    def _permission_error(exc: OSError) -> None:
        log.error(
            "permission denied opening/grabbing an input device (%s). See the "
            "README section 'Permissions' - you likely need the udev rule "
            "and/or 'input' group membership installed by install.sh.",
            exc,
        )
        catlock.close()
        sys.exit(1)

    try:
        attached = catlock.attach_initial()
    except PermissionError as exc:
        _permission_error(exc)
    if attached == 0:
        log.error(
            "none of the configured keyboards (%s) is present. Run "
            "'python3 catlock.py --identify' and set device_paths (or "
            "device_path / device_name) in your config.",
            ", ".join(str(s) for s in keyboard_specs),
        )
        catlock.close()
        sys.exit(1)

    try:
        catlock.run()
    except PermissionError as exc:
        _permission_error(exc)
    except SystemExit:
        pass
    except Exception:
        log.exception("catlock crashed unexpectedly")
        sys.exit(1)


if __name__ == "__main__":
    main()
