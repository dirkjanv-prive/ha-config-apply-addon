#!/usr/bin/env python3
"""HA Config Apply add-on.

Reacts to Home Assistant button presses:
  - apply button    -> pull main, apply changed dashboards/automations, verify
                       (automatic rollback when apply or verify fails)
  - export-to-main  -> export live HA into desired/, commit + push straight to main
  - export-to-branch-> export, commit to a new drift/<ts> branch, open a PR

Talks to Home Assistant through the Supervisor proxy (no HA token). Uses a
GitHub token for git (handed over via GIT_ASKPASS, never stored in the remote
URL); apply needs only read, export needs read-write on the repo.

Design: the websocket reader thread only reads events and enqueues actions.
One worker thread executes them, guarded by a global lock, so apply and export
never run concurrently and the websocket keeps being serviced during long runs.
"""
from __future__ import annotations

import atexit
import dataclasses
import json
import os
import pathlib
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

try:
    import websocket  # websocket-client
except ImportError:  # pragma: no cover - only missing in bare dev envs
    websocket = None

VERSION = "0.4.0"

CORE_BASE = "http://supervisor/core"
CORE_WS = "ws://supervisor/core/websocket"
GH_API = "https://api.github.com"

KEEP_BACKUPS = 5
SCRIPT_TIMEOUT = 900
HTTP_TIMEOUT = 15
WS_TIMEOUT = 30

# Serialises apply/export across the whole process.
WORK_LOCK = threading.Lock()


@dataclasses.dataclass
class Settings:
    repo: str
    supervisor_token: str
    ref: str = "main"
    gh_token: str = ""
    status_entity: str = ""
    scope: str = "changed"
    git_name: str = "HA Config Apply"
    git_email: str = "ha-config-apply@users.noreply.github.com"
    apply_button: str = ""
    export_main_button: str = ""
    export_branch_button: str = ""
    notify_service: str = ""
    repo_dir: pathlib.Path = pathlib.Path("/data/repo")
    sha_file: pathlib.Path = pathlib.Path("/data/last_sha")

    @classmethod
    def from_options(cls, options: dict, supervisor_token: str) -> "Settings":
        def s(key: str, default: str = "") -> str:
            return str(options.get(key) or default).strip()

        return cls(
            repo=options["github_repo"],
            supervisor_token=supervisor_token,
            ref=s("github_ref", "main"),
            gh_token=s("github_token"),
            status_entity=s("status_entity"),
            scope=s("apply_scope", "changed"),
            git_name=s("git_name", "HA Config Apply"),
            git_email=s("git_email", "ha-config-apply@users.noreply.github.com"),
            apply_button=options["button_entity"],
            export_main_button=s("export_main_button"),
            export_branch_button=s("export_branch_button"),
            notify_service=s("notify_service"),
        )

    @property
    def backups_dir(self) -> pathlib.Path:
        return self.repo_dir / "backups"


_SETTINGS: Settings | None = None


def configure(settings: Settings) -> None:
    global _SETTINGS
    _SETTINGS = settings


def cfg() -> Settings:
    if _SETTINGS is None:
        raise RuntimeError("run.configure() has not been called")
    return _SETTINGS


def load_options(path: str | os.PathLike = "/data/options.json") -> dict:
    return json.loads(pathlib.Path(path).read_text())


def get_supervisor_token() -> str:
    return os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HASSIO_TOKEN") or ""


# ---- logging / scrubbing ---------------------------------------------------
_URL_CREDS = re.compile(r"(https?://)[^/@\s]+@")


def scrub(text: object) -> str:
    """Remove secrets from any text that may be logged or shown."""
    out = str(text)
    if _SETTINGS is not None:
        for secret in (_SETTINGS.gh_token, _SETTINGS.supervisor_token):
            if secret:
                out = out.replace(secret, "***")
    return _URL_CREDS.sub(r"\1***@", out)


def log(msg: object) -> None:
    print(f"[config_apply] {scrub(msg)}", flush=True)


def now() -> str:
    return time.strftime("%H:%M")


def last_line(text: str, default: str = "onbekende fout") -> str:
    lines = [ln for ln in (text or "").strip().splitlines() if ln.strip()]
    return lines[-1].strip() if lines else default


# ---- HA REST via Supervisor proxy ------------------------------------------
def core_rest(path: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{CORE_BASE}/api{path}", data=data, method=method,
        headers={"Authorization": f"Bearer {cfg().supervisor_token}",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            return json.loads(resp.read().decode() or "null")
    except urllib.error.HTTPError as e:
        raise RuntimeError(
            f"{method} {path} -> {e.code}: {e.read().decode(errors='replace')}")


def set_status(msg: str) -> None:
    msg = scrub(msg)
    log(f"status: {msg}")
    entity = cfg().status_entity
    if not entity:
        return
    value = msg[:250]
    try:
        if entity.split(".", 1)[0] == "input_text":
            core_rest("/services/input_text/set_value", "POST",
                      {"entity_id": entity, "value": value})
        else:
            core_rest(f"/states/{entity}", "POST", {"state": value})
    except Exception as e:
        log(f"could not write status entity: {e}")


def notify(message: str) -> None:
    """Optionally announce a result via the configured notify service."""
    service = cfg().notify_service
    if not service:
        return
    domain, _, name = service.partition(".")
    if not domain or not name:
        log(f"invalid notify_service '{service}', expected domain.service")
        return
    try:
        core_rest(f"/services/{domain}/{name}", "POST",
                  {"title": "HA Config Apply", "message": scrub(message)})
    except Exception as e:
        log(f"notify failed: {e}")


def report(text: str, sha: str = "", unmanaged: int = 0) -> None:
    """Write the status entity and (optionally) send a notification."""
    set_status(text)
    msg = scrub(text)
    if sha:
        msg += f" [commit {sha[:7]}]"
    if unmanaged:
        msg += f" [{unmanaged} unmanaged]"
    notify(msg)


# ---- git (token via GIT_ASKPASS, never in the remote URL) ------------------
_ASKPASS_SCRIPT = """#!/bin/sh
case "$1" in
  Username*) echo "x-access-token" ;;
  *) echo "$CONFIG_APPLY_GH_TOKEN" ;;
esac
"""
_askpass_path: str | None = None


def _cleanup_askpass() -> None:
    global _askpass_path
    if _askpass_path:
        shutil.rmtree(os.path.dirname(_askpass_path), ignore_errors=True)
        _askpass_path = None


def askpass_helper() -> str:
    """Create (once) a mode 700 helper that prints the token from the env."""
    global _askpass_path
    if _askpass_path and os.path.exists(_askpass_path):
        return _askpass_path
    d = tempfile.mkdtemp(prefix="cfgapply-")
    os.chmod(d, 0o700)
    path = os.path.join(d, "askpass.sh")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
    with os.fdopen(fd, "w", newline="\n") as f:
        f.write(_ASKPASS_SCRIPT)
    os.chmod(path, stat.S_IRWXU)
    _askpass_path = path
    atexit.register(_cleanup_askpass)
    return path


def git_env() -> dict:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if cfg().gh_token:
        env["GIT_ASKPASS"] = askpass_helper()
        env["CONFIG_APPLY_GH_TOKEN"] = cfg().gh_token
    return env


def repo_url() -> str:
    return f"https://github.com/{cfg().repo}.git"


def _run(cmd: list[str], cwd=None, env=None, timeout=None):
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=timeout)


def git(*args: str) -> str:
    r = _run(["git", *args], cwd=cfg().repo_dir, env=git_env())
    if r.returncode != 0:
        raise RuntimeError(scrub(f"git {args[0]} failed: {r.stderr.strip()}"))
    return r.stdout.strip()


def ensure_clone() -> None:
    c = cfg()
    if not (c.repo_dir / ".git").exists():
        c.repo_dir.mkdir(parents=True, exist_ok=True)
        r = _run(["git", "clone", "--branch", c.ref, repo_url(), str(c.repo_dir)],
                 env=git_env())
        if r.returncode != 0:
            raise RuntimeError(scrub(f"git clone failed: {r.stderr.strip()}"))
    else:
        # also removes credentials left in the URL by older versions
        git("remote", "set-url", "origin", repo_url())
    git("config", "user.name", c.git_name)
    git("config", "user.email", c.git_email)


def clean_main() -> str:
    """Reset the working tree to the tip of origin/REF and return the sha."""
    ref = cfg().ref
    git("fetch", "origin", ref)
    git("checkout", "-B", ref, f"origin/{ref}")
    return git("rev-parse", "HEAD")


def has_changes() -> bool:
    return bool(git("status", "--porcelain"))


def gh_open_pr(head: str, title: str, body: str) -> str:
    c = cfg()
    data = json.dumps({"title": title, "head": head, "base": c.ref, "body": body}).encode()
    req = urllib.request.Request(
        f"{GH_API}/repos/{c.repo}/pulls", data=data, method="POST",
        headers={"Authorization": f"Bearer {c.gh_token}",
                 "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "User-Agent": "ha-config-apply"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            res = json.loads(resp.read().decode())
        return f"#{res.get('number')}"
    except urllib.error.HTTPError as e:
        raise RuntimeError(scrub(
            f"PR create -> {e.code}: {e.read().decode(errors='replace')}"))


# ---- repo scripts ----------------------------------------------------------
def apply_env() -> dict:
    return {
        **os.environ,
        "HA_URL": CORE_BASE,
        "HA_TOKEN": cfg().supervisor_token,
        "HA_WS_URL": CORE_WS,
        "HA_CONFIG_DIR": "/homeassistant",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
    }


def run_script(name: str, *args: str):
    script = str(cfg().repo_dir / "scripts" / name)
    return _run([sys.executable, script, *args], cwd=cfg().repo_dir,
                env=apply_env(), timeout=SCRIPT_TIMEOUT)


def parse_unmanaged(output: str) -> int:
    """Count unmanaged items in script output.

    Preferred: the last 'UNMANAGED_COUNT=N' line (apply_ha.py --report-unmanaged).
    Fallback: lines starting with 'UNMANAGED:' ('UNMANAGED: 3 items' counts 3,
    a line without a number counts as 1).
    """
    counts = re.findall(r"^UNMANAGED_COUNT=(\d+)", output or "", re.MULTILINE)
    if counts:
        return int(counts[-1])
    total = 0
    for line in (output or "").splitlines():
        if line.startswith("UNMANAGED:"):
            m = re.search(r"\d+", line[len("UNMANAGED:"):])
            total += int(m.group()) if m else 1
    return total


def script_help() -> str:
    """Help text of the repo's apply_ha.py, used to detect supported flags."""
    try:
        h = run_script("apply_ha.py", "--help")
        return (h.stdout or "") + (h.stderr or "")
    except Exception as e:
        log(f"could not read apply_ha.py --help: {e}")
        return ""


def report_unmanaged(help_text: str, fallback_output: str = "") -> int:
    """Run `apply_ha.py --report-unmanaged` (read only) and return the count."""
    if "--report-unmanaged" not in help_text:
        return parse_unmanaged(fallback_output)
    try:
        r = run_script("apply_ha.py", "--report-unmanaged")
        log(r.stdout)
        if r.returncode == 0:
            return parse_unmanaged(r.stdout)
        log(f"report-unmanaged failed: {last_line(r.stderr or r.stdout)}")
    except Exception as e:
        log(f"report-unmanaged error: {e}")
    return parse_unmanaged(fallback_output)


# ---- rollback --------------------------------------------------------------
ROLLBACK_OK = "ok"
ROLLBACK_UNSUPPORTED = "unsupported"
ROLLBACK_FAILED = "failed"
ROLLBACK_SKIPPED = "skipped"

_PROCESSED_RE = re.compile(r"Processed [1-9]\d* change")
_ROLLBACK_DONE_RE = re.compile(r"Rollback done \((\d+) failure")


def rollback_last(help_text: str | None = None) -> str:
    """Run `apply_ha.py --rollback-last` if the repo script supports it."""
    try:
        if help_text is None:
            help_text = script_help()
        if "--rollback-last" not in help_text:
            log("rollback not supported by repo script")
            return ROLLBACK_UNSUPPORTED
        r = run_script("apply_ha.py", "--rollback-last")
        log(r.stdout)
        if r.returncode != 0:
            log(f"rollback failed: {last_line(r.stderr or r.stdout)}")
            return ROLLBACK_FAILED
        return ROLLBACK_OK
    except Exception as e:
        log(f"rollback error: {e}")
        return ROLLBACK_FAILED


ROLLBACK_TEXT = {
    ROLLBACK_OK: "rollback uitgevoerd",
    ROLLBACK_UNSUPPORTED: "rollback niet beschikbaar",
    ROLLBACK_FAILED: "rollback MISLUKT",
    ROLLBACK_SKIPPED: "rollback overgeslagen (geen run-log van deze run)",
}

# ---- backups hygiene -------------------------------------------------------
# Items look like "<name>-<timestamp>[.ext]" (e.g. dashboard-20261218-101500.json).
_BACKUP_RE = re.compile(r"^(?P<name>.+?)[-_.](?P<ts>\d{8}[-_T.]?\d{4,6}.*)$")


def prune_backups(keep: int = KEEP_BACKUPS) -> int:
    """Keep the newest `keep` backups per item name; return the number removed.

    Idempotent and defensive: anything not matching the naming scheme is left alone.
    """
    root = cfg().backups_dir
    removed = 0
    try:
        if not root.is_dir():
            return 0
        groups: dict[str, list[tuple[str, float, pathlib.Path]]] = {}
        for entry in root.iterdir():
            m = _BACKUP_RE.match(entry.name)
            if not m:
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            groups.setdefault(m.group("name"), []).append((m.group("ts"), mtime, entry))
        for items in groups.values():
            items.sort(key=lambda t: (t[0], t[1]), reverse=True)
            for _, _, path in items[keep:]:
                try:
                    if path.is_dir() and not path.is_symlink():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
                    removed += 1
                except OSError as e:
                    log(f"could not prune {path.name}: {e}")
    except Exception as e:
        log(f"prune_backups failed: {e}")
    return removed


# ---- operations ------------------------------------------------------------
class ApplyError(Exception):
    """Apply or verify failed after the repo script ran (rollback eligible)."""


def run_export() -> None:
    r = run_script("export_ha.py")
    log(r.stdout)
    if r.returncode != 0:
        raise RuntimeError(last_line(r.stderr or r.stdout))


def do_apply() -> None:
    sha = ""
    unmanaged = 0
    rb = None
    try:
        set_status(f"Bezig met toepassen... ({now()})")
        ensure_clone()
        sha = clean_main()
        c = cfg()
        last = c.sha_file.read_text().strip() if c.sha_file.exists() else ""
        help_text = script_help()
        on_mismatch = "--rollback-on-mismatch" in help_text
        args = ["--changed-since", last] if c.scope == "changed" and last else ["--all"]
        if on_mismatch:
            args.append("--rollback-on-mismatch")
        try:
            r = run_script("apply_ha.py", *args)
            log(r.stdout)
            out = r.stdout or ""
            if r.returncode != 0:
                done = _ROLLBACK_DONE_RE.search(out)
                if done:  # the script rolled back by itself
                    rb = ROLLBACK_OK if done.group(1) == "0" else ROLLBACK_FAILED
                elif _PROCESSED_RE.search(out):
                    rb = rollback_last(help_text)
                else:
                    # run-log may be stale (apply died midway or nothing was
                    # processed): --rollback-last would undo the previous run.
                    rb = ROLLBACK_SKIPPED
                raise ApplyError(last_line(out or r.stderr))
            processed = bool(_PROCESSED_RE.search(out))
            v = run_script("apply_ha.py", "--verify")
            log(v.stdout)
            if v.returncode != 0:
                if on_mismatch:
                    # applied items were already verified by the script; the
                    # mismatch is elsewhere, so this run is not undone.
                    rb = ROLLBACK_SKIPPED
                elif processed:
                    rb = rollback_last(help_text)
                else:
                    rb = ROLLBACK_SKIPPED
                raise ApplyError("verify vond een afwijking")
            unmanaged = report_unmanaged(help_text, out)
        except ApplyError:
            raise
        except (OSError, subprocess.SubprocessError) as e:
            rb = ROLLBACK_SKIPPED
            raise ApplyError(f"script niet uitvoerbaar: {e}")
        c.sha_file.write_text(sha)
        text = f"Toegepast OK - {sha[:7]}"
        if unmanaged:
            text += f", {unmanaged} unmanaged"
        report(f"{text} ({now()})", sha, unmanaged)
    except ApplyError as e:
        # last_sha is intentionally left untouched so the next apply retries.
        report(f"FOUT (apply), {ROLLBACK_TEXT[rb or ROLLBACK_UNSUPPORTED]}: {e} ({now()})",
               sha, unmanaged)
        log(f"apply failed: {e}; rollback={rb}")
    except Exception as e:
        report(f"FOUT (apply): {e} ({now()})", sha, unmanaged)
        log(f"apply failed: {e}")
    finally:
        prune_backups()

def do_export_main() -> None:
    # Deliberate human-only action: commits straight to the configured ref.
    try:
        set_status(f"Bezig met export naar main... ({now()})")
        ensure_clone()
        clean_main()
        run_export()
        if not has_changes():
            report(f"Export: geen wijzigingen ({now()})")
            return
        git("add", "-A")
        git("commit", "-m", "chore: export live HA state to desired/")
        git("push", "origin", f"HEAD:{cfg().ref}")
        sha = git("rev-parse", "HEAD")
        cfg().sha_file.write_text(sha)  # avoid re-applying our own export
        report(f"Export naar main OK - {sha[:7]} ({now()})", sha)
    except Exception as e:
        report(f"FOUT (export main): {e} ({now()})")
        log(f"export-main failed: {e}")
    finally:
        prune_backups()


def do_export_branch() -> None:
    try:
        set_status(f"Bezig met export naar branch... ({now()})")
        ensure_clone()
        clean_main()
        run_export()
        if not has_changes():
            report(f"Export: geen wijzigingen ({now()})")
            return
        branch = "drift/" + time.strftime("%Y%m%d-%H%M%S")
        git("checkout", "-b", branch)
        git("add", "-A")
        git("commit", "-m", "chore: export live HA state (drift)")
        sha = git("rev-parse", "HEAD")
        git("push", "origin", branch)
        pr = gh_open_pr(branch, "Drift: live HA state export",
                        "Automatische export van de live HA-staat naar `desired/`. "
                        "Review en merge om de wijzigingen vast te leggen.")
        git("checkout", "-B", cfg().ref, f"origin/{cfg().ref}")  # back to clean main
        report(f"Export-PR geopend: {pr} ({now()})", sha)
    except Exception as e:
        report(f"FOUT (export branch): {e} ({now()})")
        log(f"export-branch failed: {e}")
        try:  # leave the clone on a clean ref for the next run
            git("checkout", "-f", "-B", cfg().ref, f"origin/{cfg().ref}")
        except Exception:
            pass
    finally:
        prune_backups()


# ---- queue + worker --------------------------------------------------------
BUSY_DROPPED = "Bezig, druk genegeerd"


class Dispatcher:
    """Queue of actions drained by exactly one worker thread."""

    def __init__(self, actions: dict):
        self.actions = actions  # action name -> callable
        self.q: queue.Queue = queue.Queue()
        self._state = threading.Lock()
        self._pending: set[str] = set()
        self.current: str | None = None

    def is_idle(self) -> bool:
        with self._state:
            return self.current is None and not self._pending

    def submit(self, action: str) -> str:
        """Enqueue an action; returns 'queued', 'queued_busy' or 'dropped'."""
        with self._state:
            busy = self.current is not None or bool(self._pending)
            if action in self._pending or action == self.current:
                result = "dropped"
            else:
                self._pending.add(action)
                self.q.put(action)
                result = "queued_busy" if busy else "queued"
        if result == "dropped":
            log(f"press dropped, '{action}' already running or queued")
            set_status(f"{BUSY_DROPPED} ({now()})")
        elif result == "queued_busy":
            log(f"'{action}' queued behind running work")
        return result

    def process_one(self, block: bool = True) -> bool:
        """Run one queued action. Returns False on stop sentinel / empty queue."""
        try:
            action = self.q.get(block=block)
        except queue.Empty:
            return False
        if action is None:
            return False
        with self._state:
            self._pending.discard(action)
            self.current = action
        try:
            with WORK_LOCK:
                self.actions[action]()
        except Exception as e:  # handlers report their own errors; never kill the worker
            log(f"action '{action}' crashed: {e}")
        finally:
            with self._state:
                self.current = None
        return True

    def run_worker(self) -> None:
        while self.process_one():
            pass

    def stop(self) -> None:
        self.q.put(None)


# ---- websocket listener ----------------------------------------------------
def build_routes(c: Settings) -> dict[str, str]:
    routes = {c.apply_button: "apply"}
    if c.export_main_button:
        routes[c.export_main_button] = "export_main"
    if c.export_branch_button:
        routes[c.export_branch_button] = "export_branch"
    return routes


def handle_message(msg: dict, routes: dict[str, str], dispatcher: Dispatcher) -> None:
    if msg.get("type") != "event":
        return
    data = msg.get("event", {}).get("data", {})
    ent = data.get("entity_id")
    if ent in routes and data.get("new_state"):
        log(f"button pressed: {ent}")
        dispatcher.submit(routes[ent])


def read_loop(ws, routes: dict[str, str], dispatcher: Dispatcher) -> None:
    """Read events until the connection fails. Keeps the link alive with pings."""
    next_id = 2
    while True:
        try:
            raw = ws.recv()
        except websocket.WebSocketTimeoutException:
            ws.send(json.dumps({"id": next_id, "type": "ping"}))
            next_id += 1
            continue
        if not raw:
            raise RuntimeError("websocket closed")
        handle_message(json.loads(raw), routes, dispatcher)


def listen(dispatcher: Dispatcher, routes: dict[str, str]) -> None:
    c = cfg()
    while True:
        ws = None
        try:
            ws = websocket.create_connection(CORE_WS, timeout=WS_TIMEOUT)
            json.loads(ws.recv())  # auth_required
            ws.send(json.dumps({"type": "auth", "access_token": c.supervisor_token}))
            if json.loads(ws.recv()).get("type") != "auth_ok":
                raise RuntimeError("WS auth failed")
            ws.send(json.dumps({"id": 1, "type": "subscribe_events",
                                "event_type": "state_changed"}))
            log(f"listening for presses on: {', '.join(routes)}")
            if dispatcher.is_idle():
                set_status(f"Gereed ({now()})")
            read_loop(ws, routes, dispatcher)
        except Exception as e:
            log(f"listener error: {e}; reconnecting in 10s")
            time.sleep(10)
        finally:
            try:
                if ws:
                    ws.close()
            except Exception:
                pass


def main() -> None:
    token = get_supervisor_token()
    if not token:
        print("[config_apply] FATAL: no SUPERVISOR_TOKEN in environment. "
              "The add-on needs 'hassio_api: true' in config.yaml.", flush=True)
        raise SystemExit(1)
    configure(Settings.from_options(load_options(), token))
    c = cfg()
    log(f"starting v{VERSION}; repo={c.repo} ref={c.ref}")
    dispatcher = Dispatcher({"apply": do_apply, "export_main": do_export_main,
                             "export_branch": do_export_branch})
    threading.Thread(target=dispatcher.run_worker, name="worker", daemon=True).start()
    listen(dispatcher, build_routes(c))


if __name__ == "__main__":
    main()
