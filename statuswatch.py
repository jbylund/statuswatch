#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["rumps>=0.4.0"]
# ///
"""statuswatch — glance at Statuspage-backed services, notify on state change.

    statuswatch.py            one-shot status, including which components are degraded
    statuswatch.py menubar    live red/yellow/green light in the macOS menu bar
    statuswatch.py watch      poll forever in the terminal, notify on every change
    statuswatch.py test       fire a test notification; `test <backend>` for just one

    statuswatch.py install-agent    run menubar at login via launchd
    statuswatch.py uninstall-agent  undo that
    statuswatch.py install-app      make a double-clickable app in /Applications
    statuswatch.py uninstall-app    undo that

Environment:
    STATUSWATCH_INTERVAL   seconds between polls (default 60)
    STATUSWATCH_NOTIFIER   auto | alerter | osascript | terminal-notifier
                           (default auto: alerter if installed, else osascript)
"""

import concurrent.futures
import json
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

SERVICES = [
    ("GitHub", "www.githubstatus.com"),
    # ("npm", "status.npmjs.org"),
    # ("Cloudflare", "www.cloudflarestatus.com"),
    # ("Docker Hub", "status.docker.com"),
    # ("PyPI", "status.python.org"),
]

STATE_DIR = Path(__file__).resolve().parent / "state"
INTERVAL = int(os.environ.get("STATUSWATCH_INTERVAL", "60"))
TIMEOUT = 10

DOTS = {"none": "🟢", "minor": "🟡", "major": "🟠", "critical": "🔴"}
UNKNOWN = "⚪"

# How alarming each indicator is. "unreachable" means we don't know, which is
# worth showing but shouldn't outrank an outage we've actually confirmed.
RANK = {"none": 0, "unreachable": 1, "minor": 2, "major": 3, "critical": 4}


@dataclass
class Status:
    name: str
    host: str
    indicator: str
    description: str
    components: list[str] = field(default_factory=list)

    @property
    def dot(self) -> str:
        return DOTS.get(self.indicator, UNKNOWN)

    @property
    def rank(self) -> int:
        return RANK.get(self.indicator, 1)

    @property
    def url(self) -> str:
        return f"https://{self.host}"

    @property
    def ok(self) -> bool:
        return self.indicator == "none"


# --- fetching ---------------------------------------------------------------


def _get_json(host: str, path: str):
    req = urllib.request.Request(
        f"https://{host}{path}", headers={"User-Agent": "statuswatch"}
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.load(resp)


def fetch(name: str, host: str) -> Status:
    """Never raises; unreachable hosts report as such."""
    try:
        data = _get_json(host, "/api/v2/status.json")
        indicator = data["status"]["indicator"]
        description = data["status"]["description"]
    except Exception as exc:
        return Status(name, host, "unreachable", f"could not reach {host} ({exc})")
    status = Status(name, host, indicator, description)
    if not status.ok:
        status.components = fetch_broken_components(host)
    return status


def fetch_broken_components(host: str) -> list[str]:
    """Names of every component not currently operational."""
    try:
        data = _get_json(host, "/api/v2/components.json")
    except Exception:
        return []
    return [
        f"{c['name']}: {c['status'].replace('_', ' ')}"
        for c in data.get("components", [])
        if not c.get("group") and c.get("status") != "operational"
    ]


def fetch_all() -> list[Status]:
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(len(SERVICES), 1)) as pool:
        return list(pool.map(lambda svc: fetch(*svc), SERVICES))


# --- notifications ----------------------------------------------------------


# What "auto" reaches for, best first. alerter wins when it's installed: it is
# clickable, grouped, and actively maintained. osascript is the floor — it can
# do neither, but it ships with macOS, so it is always there.
AUTO_ORDER = ("alerter", "osascript")
OPEN_ACTION = "Open Status Page"
# Tokens alerter prints when the user engages with the notification rather than
# dismissing it. A single --actions value comes back as the action's own label.
CLICK_TOKENS = frozenset({OPEN_ACTION, "@CONTENTCLICKED", "@ACTIONCLICKED"})

# alerter waiters, so a short-lived command can outlive its own main() long
# enough for the user to click. The menu bar app never needs this — it runs
# forever — but `test` would otherwise exit and kill the watcher thread.
_PENDING_CLICKS: list[threading.Thread] = []
CLICK_WAIT = 120  # seconds `test` lingers waiting for you to click


def backend_path(backend: str) -> str | None:
    """Where a backend's executable lives, or None if it isn't installed."""
    if backend == "osascript":
        return shutil.which("osascript")
    return shutil.which(backend) or shutil.which(
        str(Path.home() / ".local/bin" / backend)
    )


def choose_backend(preference: str | None = None) -> str:
    """Resolve STATUSWATCH_NOTIFIER (auto | alerter | osascript | terminal-notifier).

    "auto" picks the best *installed* backend. Note that installed is all we can
    check: whether a notification actually reaches the screen is undetectable
    from in here, since every backend exits 0 whether or not a banner renders.
    That is why terminal-notifier, which delivers nothing on current macOS, is
    never chosen automatically despite being present on this machine.
    """
    preference = preference or os.environ.get("STATUSWATCH_NOTIFIER", "auto")
    if preference != "auto":
        return preference
    return next((b for b in AUTO_ORDER if backend_path(b)), AUTO_ORDER[-1])


def _log_failure(backend: str, detail: str) -> None:
    """Never let a notification failure be silent: a backend that exits nonzero
    (or isn't installed) is exactly the failure we cannot see from a background
    thread in a menu bar app."""
    print(f"statuswatch: {backend} {detail}", file=sys.stderr, flush=True)


def _run(backend: str, cmd: list[str]) -> None:
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except OSError as exc:
        _log_failure(backend, f"could not run: {exc}")
        return
    if result.returncode != 0 or result.stderr.strip():
        _log_failure(
            backend, f"exit={result.returncode} stderr={result.stderr.strip()!r}"
        )


def _notify_alerter(exe: str, title: str, message: str, sound: str, url: str) -> None:
    """alerter has no -open. It blocks until the user acts, then prints a token
    on stdout, so we wait on a thread and do the opening ourselves. That also
    buys us a labeled button instead of only a clickable notification body."""
    cmd = [
        exe,
        "--title", title,
        "--message", message,
        "--sound", sound,
        "--group", f"statuswatch-{url}",
        "--actions", OPEN_ACTION,
    ]

    def wait_for_click() -> None:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True)
        except OSError as exc:
            _log_failure("alerter", f"could not run: {exc}")
            return
        if result.stdout.strip() in CLICK_TOKENS:
            webbrowser.open(url)

    waiter = threading.Thread(target=wait_for_click, daemon=True)
    waiter.start()
    # Drop already-clicked waiters, or the menu bar app accumulates one dead
    # thread reference per notification for as long as it runs.
    _PENDING_CLICKS[:] = [t for t in _PENDING_CLICKS if t.is_alive()]
    _PENDING_CLICKS.append(waiter)


def wait_for_clicks(timeout: float) -> None:
    """Block while alerter notifications are still awaiting a click."""
    deadline = time.monotonic() + timeout
    for waiter in _PENDING_CLICKS:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        waiter.join(remaining)


def _notify_terminal_notifier(
    exe: str, title: str, message: str, sound: str, url: str
) -> None:
    """Clickable and groupable via -open, but built on NSUserNotification, which
    current macOS ignores: it exits 0 and delivers nothing."""
    _run("terminal-notifier", [
        exe,
        "-title", title,
        "-message", message,
        "-sound", sound,
        "-open", url,
        "-group", f"statuswatch-{url}",
    ])


def _notify_osascript(
    exe: str, title: str, message: str, sound: str, url: str
) -> None:
    """Always available, but cannot open `url` or group; posts as Script Editor.

    The strings go across as arguments rather than interpolated into the script:
    AppleScript understands only \\" \\\\ \\t \\n and \\r, so any escaping scheme
    that emits \\uXXXX — json.dumps does by default — turns the emoji in our
    titles into a parse error.
    """
    script = (
        "on run {t, m, s}\n"
        "display notification m with title t sound name s\n"
        "end run"
    )
    _run("osascript", [exe, "-e", script, title, message, sound])


# Every handler takes (exe, title, message, sound, url). Deriving BACKENDS from
# this table rather than keeping a second list means a backend without a handler
# is not a bug to guard against — it cannot be written in the first place.
NOTIFIERS = {
    "alerter": _notify_alerter,
    "osascript": _notify_osascript,
    "terminal-notifier": _notify_terminal_notifier,
}
BACKENDS = tuple(NOTIFIERS)


def notify(title: str, message: str, sound: str, url: str, backend: str | None = None) -> None:
    """Post a notification, opening `url` on click where the backend allows it."""
    chosen = choose_backend(backend)
    handler = NOTIFIERS.get(chosen)
    if handler is None:
        # A miss can only mean a bad STATUSWATCH_NOTIFIER value, so log and carry
        # on. Raising here would let a typo kill the menu bar app's poll thread.
        _log_failure(chosen, f"is not a known backend; expected one of {', '.join(BACKENDS)}")
        return
    exe = backend_path(chosen)
    if exe is None:
        _log_failure(chosen, "is not installed; no notification sent")
        return
    handler(exe, title, message, sound, url)


def announce(status: Status, previous: str) -> None:
    """Notify about a confirmed transition (not the first observation)."""
    if status.ok:
        notify(f"✅ {status.name} is back", status.description, "Glass", status.url)
    else:
        notify(
            f"⚠️ {status.name}: {status.description}",
            f"Was: {previous}",
            "Basso",
            status.url,
        )


# --- change detection -------------------------------------------------------


class StateStore:
    """Remembers the last indicator per host on disk, so a restart doesn't
    re-announce an outage that's already been reported."""

    def __init__(self, directory: Path = STATE_DIR):
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.previous = ""  # indicator seen before the most recent transition

    def _path(self, host: str) -> Path:
        return self.directory / host

    def transition(self, status: Status) -> str | None:
        """Record the new indicator; return "initial", "changed", or None."""
        path = self._path(status.host)
        previous = path.read_text().strip() if path.exists() else ""
        if previous == status.indicator:
            return None
        path.write_text(status.indicator + "\n")
        self.previous = previous
        return "initial" if not previous else "changed"


# --- modes ------------------------------------------------------------------


def glance() -> int:
    statuses = fetch_all()
    for status in statuses:
        print(f"{status.dot} {status.name}: {status.description}")
        for component in status.components:
            print(f"    {component}")
    return 0 if all(s.ok for s in statuses) else 1


def watch() -> int:
    store = StateStore()
    print(f"statuswatch: polling every {INTERVAL}s. Ctrl-C to stop.")
    while True:
        for status in fetch_all():
            stamp = datetime.now().strftime("%H:%M:%S")
            kind = store.transition(status)
            if kind == "initial":
                print(f"{stamp} {status.dot} {status.name}: {status.description} (initial)")
            elif kind == "changed":
                verb = "RECOVERED — " if status.ok else ""
                print(f"{stamp} {status.dot} {status.name}: {verb}{status.description}")
                announce(status, store.previous)
            else:
                print(f"{stamp} {status.dot} {status.name}: {status.description}")
        time.sleep(INTERVAL)


def menubar() -> int:
    try:
        import rumps
    except ImportError:
        sys.exit(
            "menubar mode needs rumps. Run this script with `uv run statuswatch.py menubar`,\n"
            "or install it yourself: pip install rumps"
        )

    class StatusWatchApp(rumps.App):
        def __init__(self):
            super().__init__("statuswatch", title=UNKNOWN, quit_button="Quit")
            self._store = StateStore()
            self._lock = threading.Lock()
            self._pending: tuple[list[Status], datetime] | None = None
            self._wake = threading.Event()
            threading.Thread(target=self._poll_forever, daemon=True).start()
            # The poller runs off the main thread; AppKit only tolerates UI
            # changes on it, so hand results over through _pending and let this
            # timer apply them.
            self._timer = rumps.Timer(self._sync, 1)
            self._timer.start()

        def _poll_forever(self) -> None:
            while True:
                statuses = fetch_all()
                for status in statuses:
                    if self._store.transition(status) == "changed":
                        announce(status, self._store.previous)
                with self._lock:
                    self._pending = (statuses, datetime.now())
                self._wake.wait(INTERVAL)
                self._wake.clear()

        def _sync(self, _timer) -> None:
            with self._lock:
                pending, self._pending = self._pending, None
            if pending is None:
                return
            statuses, checked_at = pending
            self.title = self._summary(statuses)
            self.menu.clear()
            items: list = []
            for status in statuses:
                open_page = self._opener(status.url)
                item = rumps.MenuItem(
                    f"{status.dot}  {status.name} — {status.description}",
                    callback=open_page,
                )
                if status.components:
                    # A row that owns a submenu swallows its own click on macOS
                    # — hovering opens the submenu instead of firing the
                    # callback — so the status page needs a way in from inside.
                    item.add(rumps.MenuItem("Open Status Page", callback=open_page))
                    item.add(rumps.separator)
                    # Deliberately callback-free, which renders them grayed out.
                    # Statuspage has no per-component URL, so a clickable
                    # "Copilot" that lands on the same page as "Git Operations"
                    # would promise a link that does not exist. These are data.
                    for component in status.components:
                        item.add(rumps.MenuItem(component))
                items.append(item)
            items += [
                rumps.separator,
                rumps.MenuItem(f"Last checked {checked_at:%H:%M:%S}"),
                rumps.MenuItem("Refresh Now", callback=self._refresh),
            ]
            self.menu.update(items)

        # Not _title: rumps.App already uses that attribute for the menu bar text.
        @staticmethod
        def _summary(statuses: list[Status]) -> str:
            worst = max(statuses, key=lambda s: s.rank)
            if worst.ok:
                return worst.dot
            degraded = [s for s in statuses if not s.ok]
            if len(degraded) == 1:
                return f"{worst.dot} {degraded[0].name}"
            return f"{worst.dot} {len(degraded)} services"

        @staticmethod
        def _opener(url: str):
            return lambda _: webbrowser.open(url)

        def _refresh(self, _sender) -> None:
            self._wake.set()

    StatusWatchApp().run()
    return 0


def test() -> int:
    """Fire a test notification. `test <backend>` tries just one, which is the
    sane way to tell which banner came from what."""
    host = SERVICES[0][1]
    requested = sys.argv[2] if len(sys.argv) > 2 else None
    if requested and requested not in BACKENDS:
        sys.exit(f"unknown backend {requested!r}; pick one of: {', '.join(BACKENDS)}")

    print(f"auto resolves to: {choose_backend()}")
    for backend in BACKENDS:
        installed = backend_path(backend)
        mark = "installed" if installed else "not installed"
        print(f"  {backend:18} {mark}")
    print()

    targets = [requested] if requested else [b for b in BACKENDS if backend_path(b)]
    for backend in targets:
        # Emoji in the title on purpose: an ASCII-only test passes even when the
        # real transition notifications are failing to parse.
        notify(
            f"⚠️ statuswatch [{backend}]",
            "Click me — I should open the GitHub status page.",
            "Glass",
            f"https://{host}",
            backend=backend,
        )
        print(f"  sent via {backend}")

    print(
        "\nPin whichever one you liked:\n"
        "  export STATUSWATCH_NOTIFIER=alerter    # clickable + grouped\n"
        "  export STATUSWATCH_NOTIFIER=osascript  # always works, no click-to-open\n"
        "  export STATUSWATCH_NOTIFIER=auto       # default: alerter, else osascript"
    )
    if _PENDING_CLICKS:
        print(f"\nWaiting up to {CLICK_WAIT}s for a click on the alerter notification…")
        wait_for_clicks(CLICK_WAIT)
    return 0


# --- launchd agent ----------------------------------------------------------


AGENT_LABEL = "io.github.jbylund.statuswatch"


def inherited_path() -> str:
    """The installing shell's PATH, minus this script's own uv environment.

    Running under `uv run` prepends an ephemeral venv bin directory keyed to a
    hash of the dependencies. It vanishes the moment those change, so baking it
    into a launcher that must keep working is a slow-motion breakage.
    """
    venv_bin = str(Path(sys.prefix) / "bin")
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return os.pathsep.join(entry for entry in entries if entry != venv_bin)


def agent_plist_path() -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{AGENT_LABEL}.plist"


def agent_log_path() -> Path:
    return Path.home() / "Library/Logs/statuswatch.log"


def build_agent_plist() -> dict:
    """Resolve every path at install time rather than shipping them in the repo."""
    uv = shutil.which("uv")
    if uv is None:
        sys.exit("install-agent needs uv on PATH (https://docs.astral.sh/uv/)")
    script = Path(__file__).resolve()
    log = str(agent_log_path())
    return {
        "Label": AGENT_LABEL,
        "ProgramArguments": [uv, "run", "--script", str(script), "menubar"],
        "WorkingDirectory": str(script.parent),
        "RunAtLoad": True,
        # Restart on a crash, but not when you pick Quit from the app's own
        # menu: a bare True would relaunch it immediately every time.
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": log,
        "StandardErrorPath": log,
        "EnvironmentVariables": {
            # Inherit the installing shell's PATH so `uv` resolves exactly the
            # way it does for you. launchd's bare PATH finds neither Homebrew
            # nor version-manager shims, and `uv` is often one of those.
            "PATH": inherited_path(),
            "STATUSWATCH_INTERVAL": str(INTERVAL),
            "STATUSWATCH_NOTIFIER": os.environ.get("STATUSWATCH_NOTIFIER", "auto"),
        },
    }


def _launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def install_agent() -> int:
    """Write and load the LaunchAgent so statuswatch starts at login."""
    path = agent_plist_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    agent_log_path().parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        plistlib.dump(build_agent_plist(), handle)

    domain = f"gui/{os.getuid()}"
    # Boot out any previous copy first; bootstrap fails outright if the label
    # is already loaded, which makes reinstalling after an edit a two-step.
    _launchctl("bootout", f"{domain}/{AGENT_LABEL}")
    result = _launchctl("bootstrap", domain, str(path))
    if result.returncode != 0:
        sys.exit(f"launchctl bootstrap failed: {result.stderr.strip()}")

    print(f"installed and loaded {path}")
    print(f"logs: {agent_log_path()}")
    print(f"to remove: {Path(sys.argv[0]).name} uninstall-agent")
    return 0


def uninstall_agent() -> int:
    """Unload the LaunchAgent and delete its plist."""
    path = agent_plist_path()
    result = _launchctl("bootout", f"gui/{os.getuid()}/{AGENT_LABEL}")
    if result.returncode != 0 and "No such process" not in result.stderr:
        print(f"launchctl bootout: {result.stderr.strip()}", file=sys.stderr)
    path.unlink(missing_ok=True)
    print(f"removed {path}")
    return 0


# --- application bundle -----------------------------------------------------


APP_BUNDLE_ID = "io.github.jbylund.statuswatch.app"


def app_bundle_path() -> Path:
    """/Applications when it is writable, else ~/Applications. Launchpad and
    Spotlight both index the two, so either is double-clickable."""
    system = Path("/Applications")
    if os.access(system, os.W_OK):
        return system / "statuswatch.app"
    return Path.home() / "Applications" / "statuswatch.app"


def build_app_launcher() -> str:
    """The shell stub inside the bundle. Paths are baked in at install time,
    the same as the launchd agent, so nothing machine-specific is committed."""
    uv = shutil.which("uv")
    if uv is None:
        sys.exit("install-app needs uv on PATH (https://docs.astral.sh/uv/)")
    script = Path(__file__).resolve()
    return "\n".join([
        "#!/bin/sh",
        "# Generated by `statuswatch.py install-app`. Re-run it if this",
        "# checkout moves or uv is reinstalled elsewhere.",
        f"export PATH={shlex.quote(inherited_path())}",
        "# Opening an app that is already up would add a second identical",
        "# light to the menu bar, and macOS will not dedupe it for us: the",
        "# bundle execs a fresh process rather than reactivating the old one.",
        f"if pgrep -f {shlex.quote(str(script) + ' menubar')} >/dev/null 2>&1; then",
        "    exit 0",
        "fi",
        f"exec {shlex.quote(uv)} run --script {shlex.quote(str(script))} menubar",
        "",
    ])


def build_app_plist() -> dict:
    return {
        "CFBundleName": "statuswatch",
        "CFBundleDisplayName": "statuswatch",
        "CFBundleIdentifier": APP_BUNDLE_ID,
        "CFBundleExecutable": "statuswatch",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1",
        # Menu bar only: no Dock icon, no entry in the app switcher.
        "LSUIElement": True,
    }


def install_app() -> int:
    """Create a double-clickable .app wrapper around `menubar`."""
    bundle = app_bundle_path()
    macos = bundle / "Contents" / "MacOS"
    macos.mkdir(parents=True, exist_ok=True)
    with (bundle / "Contents" / "Info.plist").open("wb") as handle:
        plistlib.dump(build_app_plist(), handle)
    launcher = macos / "statuswatch"
    launcher.write_text(build_app_launcher())
    launcher.chmod(0o755)

    # Without this, the bundle can take a while to surface in Spotlight and
    # Launchpad, which looks like install-app silently did nothing.
    lsregister = (
        "/System/Library/Frameworks/CoreServices.framework/Frameworks"
        "/LaunchServices.framework/Support/lsregister"
    )
    if Path(lsregister).exists():
        subprocess.run([lsregister, "-f", str(bundle)], capture_output=True)

    print(f"created {bundle}")
    print("launch it from Launchpad or Spotlight, or: open -a statuswatch")
    return 0


def uninstall_app() -> int:
    """Delete the bundle, but only if it is really ours."""
    bundle = app_bundle_path()
    info = bundle / "Contents" / "Info.plist"
    if not info.exists():
        print(f"no bundle at {bundle}")
        return 0
    with info.open("rb") as handle:
        identifier = plistlib.load(handle).get("CFBundleIdentifier")
    # Never rmtree a path we did not create: check the identifier first.
    if identifier != APP_BUNDLE_ID:
        sys.exit(f"{bundle} has id {identifier!r}, not ours; refusing to delete")
    shutil.rmtree(bundle)
    print(f"removed {bundle}")
    return 0


MODES = {
    "glance": glance,
    "menubar": menubar,
    "watch": watch,
    "test": test,
    "install-agent": install_agent,
    "uninstall-agent": uninstall_agent,
    "install-app": install_app,
    "uninstall-app": uninstall_app,
}

if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "glance"
    if mode not in MODES:
        sys.exit(f"usage: {Path(sys.argv[0]).name} [{'|'.join(MODES)}]")
    try:
        sys.exit(MODES[mode]())
    except KeyboardInterrupt:
        sys.exit(130)
