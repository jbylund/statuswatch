# statuswatch

A macOS menu bar light for [Statuspage](https://www.atlassian.com/software/statuspage)-backed
services. Green when everything is fine, and a notification the moment it isn't.

```
🟢                          all services operational
🟠 GitHub                   one service degraded
🔴 3 services               several at once
```

Clicking the light lists each service with its description, the specific components that are
broken, and a link to the status page.

Single file, no repo to clone into place, no virtualenv to manage.

## Install

Needs [uv](https://docs.astral.sh/uv/). Dependencies are declared inline
([PEP 723](https://peps.python.org/pep-0723/)) and installed on first run.

```sh
git clone https://github.com/jbylund/statuswatch.git
cd statuswatch
./statuswatch.py            # one-shot status
```

For clickable notifications, also install [alerter](https://github.com/vjeantet/alerter) — see
[notification backends](#notification-backends).

## Usage

| command | what it does |
| --- | --- |
| `./statuswatch.py` | one-shot status, including which components are degraded |
| `./statuswatch.py menubar` | live light in the menu bar |
| `./statuswatch.py watch` | poll in the terminal, notify on every change |
| `./statuswatch.py test` | fire a test notification; `test <backend>` for just one |
| `./statuswatch.py install-agent` | run `menubar` at login via launchd |
| `./statuswatch.py uninstall-agent` | undo that |
| `./statuswatch.py install-app` | make a double-clickable app in `/Applications` |
| `./statuswatch.py uninstall-app` | undo that |

Notifications fire only on a *change*, and the last indicator per host is kept in `state/`, so
restarting doesn't re-announce an outage you already know about.

## Launching it

For a normal app you can double-click, Spotlight, or keep in the Dock:

```sh
./statuswatch.py install-app
```

That builds `/Applications/statuswatch.app` (or `~/Applications` if the former is not writable)
wrapping `menubar`. It is marked `LSUIElement`, so it lives only in the menu bar — no Dock icon,
no app switcher entry. Opening it while it is already running is a no-op rather than a second
identical light.

To start it at login instead, with automatic restart on a crash:

```sh
./statuswatch.py install-agent
```

This generates a LaunchAgent with every path resolved at install time, including your current
`PATH` — launchd's default finds neither Homebrew nor version-manager shims, and `uv` is often
one of those. It restarts on a crash but not when you pick *Quit* from the app's own menu. Logs
land in `~/Library/Logs/statuswatch.log`.

Both generate their paths at install time rather than shipping them, so re-run whichever you use
if the checkout moves or uv is reinstalled elsewhere.

## Notification backends

Set `STATUSWATCH_NOTIFIER` to pick one. `auto` (the default) takes alerter when it is installed
and falls back to osascript.

| backend | opens the status page on click | grouped | notes |
| --- | --- | --- | --- |
| `alerter` | yes | yes | not in Homebrew; grab a [release binary](https://github.com/vjeantet/alerter/releases) |
| `osascript` | no | no | always present, posts as Script Editor |
| `terminal-notifier` | — | — | **does not work on current macOS**, see below |

Two things worth knowing, both of which cost real debugging time:

- **terminal-notifier silently delivers nothing.** It is built on `NSUserNotification`, which
  modern macOS ignores. It still exits 0. It is kept here as a selectable backend in case that
  ever changes, but `auto` will never pick it.
- **Whether a banner reached the screen is not detectable from inside the process.** Every
  backend exits 0 either way. `auto` therefore only checks what is *installed*, and never tries
  to infer what works.

alerter has no `--open` flag. It blocks until you act and prints a token on stdout, so
statuswatch waits on a thread and does the opening itself — which is also why the notification
gets a labeled **Open Status Page** button rather than just a clickable body.

## Configuration

| variable | default | meaning |
| --- | --- | --- |
| `STATUSWATCH_INTERVAL` | `60` | seconds between polls |
| `STATUSWATCH_NOTIFIER` | `auto` | `auto`, `alerter`, `osascript`, `terminal-notifier` |

Services live in the `SERVICES` list at the top of the script. Any Statuspage host works — the
tool just reads `/api/v2/status.json` and `/api/v2/components.json`:

```python
SERVICES = [
    ("GitHub", "www.githubstatus.com"),
    ("npm", "status.npmjs.org"),
    ("Cloudflare", "www.cloudflarestatus.com"),
]
```
