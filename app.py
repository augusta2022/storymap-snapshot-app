#!/usr/bin/env python3
"""StoryMap Snapshot: the desktop app.

Double-click to open the settings page in your web browser. "Save unsaved now"
saves a PDF of each submitted StoryMap that hasn't been saved yet, into the folder
you chose (e.g. a SharePoint library synced with OneDrive); before the deadline
these are drafts. Optionally, a timer saves everyone a few minutes after each
assignment's deadline: nothing runs in the background between deadlines.

  StoryMap Snapshot            open the settings page
  StoryMap Snapshot --auto     what the deadline timers run (no window)
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import platform
import secrets
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
import yaml

import snapshot

APP_NAME = "StoryMap Snapshot"
IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform.startswith("win")
# On Windows, running a console program (schtasks, powershell) from this windowed app flashes a black
# console window unless it is started with CREATE_NO_WINDOW.
NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WIN else {}
OLD_HOURLY_LABEL = "edu.storymap-snapshot.hourly"  # versions before Dec 10, 2026 checked every hour


# --------------------------------------------------------------------------- where things live


def app_home() -> Path:
    if os.environ.get("SNAPSHOT_APP_HOME"):
        p = Path(os.environ["SNAPSHOT_APP_HOME"])
    elif IS_MAC:
        p = Path.home() / "Library" / "Application Support" / APP_NAME
    elif IS_WIN:
        p = Path(os.environ.get("APPDATA", Path.home())) / APP_NAME
    else:
        p = Path.home() / ".storymap-snapshot"
    p.mkdir(parents=True, exist_ok=True)
    return p


HOME = app_home()
SETTINGS = HOME / "settings.json"
LOG = HOME / "log.txt"
LOCK = HOME / "running.lock"


# --------------------------------------------------------------------------- secrets
# The Canvas token lives in the Mac Keychain / Windows Credential Manager, not in a file.
# The ArcGIS sign-in is too big for Credential Manager, so it's stored encrypted on disk,
# with the encryption key in the Keychain / Credential Manager.

def _service_name() -> str:
    if not os.environ.get("SNAPSHOT_APP_HOME"):
        return APP_NAME
    import hashlib  # a stable name per test folder (hash() changes between runs)

    return f"{APP_NAME} (test {hashlib.sha256(str(HOME).encode()).hexdigest()[:8]})"


KEYRING_SERVICE = _service_name()
# Test runs (SNAPSHOT_APP_HOME) get their own timer names, so they never touch the real ones.
_TEST = KEYRING_SERVICE[len(APP_NAME):].strip().replace("(", "").replace(")", "").replace(" ", "-")
LAUNCH_LABEL = "edu.storymap-snapshot.deadlines" + (f".{_TEST}" if _TEST else "")
TASK_NAME = APP_NAME + (f" {_TEST}" if _TEST else "")
SESSION_ENC = HOME / "arcgis_session.enc"
_secret_cache: dict[str, str | None] = {}


def secret_get(name: str) -> str | None:
    if name in _secret_cache:
        return _secret_cache[name]
    try:
        import keyring

        v = keyring.get_password(KEYRING_SERVICE, name)
    except Exception as e:
        print(f"Couldn't read '{name}' from the system keychain: {e}", flush=True)
        v = None
    _secret_cache[name] = v
    return v


def secret_set(name: str, value: str | None):
    import keyring

    if value:
        keyring.set_password(KEYRING_SERVICE, name, value)
    else:
        try:
            keyring.delete_password(KEYRING_SERVICE, name)
        except Exception:
            pass
    _secret_cache[name] = value or None


def _fernet():
    from cryptography.fernet import Fernet

    key = secret_get("arcgis-key")
    if not key:
        key = Fernet.generate_key().decode()
        secret_set("arcgis-key", key)
    return Fernet(key.encode())


def save_session(state: dict):
    SESSION_ENC.write_bytes(_fernet().encrypt(json.dumps(state).encode()))
    try:
        os.chmod(SESSION_ENC, 0o600)
    except OSError:
        pass


def load_session() -> dict | None:
    if not SESSION_ENC.exists():
        return None
    try:
        return json.loads(_fernet().decrypt(SESSION_ENC.read_bytes()))
    except Exception as e:
        print(f"Couldn't unlock the saved ArcGIS sign-in ({type(e).__name__}); sign in again.", flush=True)
        return None


def _read_settings_file() -> dict | None:
    for _ in range(5):  # another process may be swapping the file in right now
        try:
            return json.loads(SETTINGS.read_text())
        except (OSError, ValueError):
            time.sleep(0.2)
    return None


def load_settings() -> dict:
    s = _read_settings_file() if SETTINGS.exists() else None
    s = s or {
        "canvas_url": "https://canvas.harvard.edu", "assignments": [],
        "folder": "", "delay_minutes": 60, "filename": "{name}_{section}"}
    if s.get("token"):  # older versions kept the token in the file: move it to the keychain
        secret_set("canvas-token", s.pop("token"))
        save_settings(s)
    s["token"] = secret_get("canvas-token") or ""
    return s


def save_settings(s: dict):
    s = dict(s)
    token = s.pop("token", None)
    if token and token != secret_get("canvas-token"):
        secret_set("canvas-token", token)
    tmp = SETTINGS.with_name("settings.json.tmp")  # write then swap: a reader never sees half a file
    tmp.write_text(json.dumps(s, indent=2))
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, SETTINGS)


def migrate_old_session():
    old = HOME / "arcgis_session.json"
    if old.exists():
        try:
            save_session(json.loads(old.read_text()))
        finally:
            old.unlink(missing_ok=True)


def detect_browser_channel() -> str | None:
    """Use the person's own Chrome or Edge, so the app needn't ship a browser."""
    if IS_MAC:
        for path, ch in (("/Applications/Google Chrome.app", "chrome"), ("/Applications/Microsoft Edge.app", "msedge"),
                         (str(Path.home() / "Applications/Google Chrome.app"), "chrome")):
            if Path(path).exists():
                return ch
        return None
    if IS_WIN:
        pf = [os.environ.get(k, "") for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        for base in pf:
            if base and Path(base, "Google/Chrome/Application/chrome.exe").exists():
                return "chrome"
        return "msedge"  # every Windows 10/11 PC has Edge
    return os.environ.get("BROWSER_CHANNEL") or None


def point_core_at_app(s: dict):
    """Reuse snapshot.py, but with this app's folders and settings."""
    cfg = {
        "canvas": {"base_url": s["canvas_url"]},
        "assignments": [a["url"] for a in s["assignments"]],
        "snapshot": {"delay_minutes": int(s.get("delay_minutes", 60)), "watch_days": 14, "parallel": 2,
                     "max_attempts": 24, "browser_channel": detect_browser_channel()},
        "naming": {"filename": s.get("filename") or "{name}_{section}"},
        "sharepoint": {"enabled": False},
    }
    (HOME / "config.yml").write_text(yaml.safe_dump(cfg))
    snapshot.CONFIG_PATH = HOME / "config.yml"
    snapshot.STATE_PATH = HOME / "captured.json"
    snapshot.SESSION_FILE = HOME / "no-plain-session-file"
    snapshot.SESSION_LOADER = load_session
    snapshot.OUTPUT = Path(os.path.expanduser(s["folder"])) if s.get("folder") else HOME / "PDFs"
    os.environ["CANVAS_TOKEN"] = s.get("token", "")


class Tee:
    """Send the core's log lines to the log file (and the console when there is one)."""

    def __init__(self, path: Path):
        self.f = open(path, "a", encoding="utf-8")
        self.console = sys.__stdout__

    def write(self, x):
        self.f.write(x)
        self.f.flush()
        if self.console:
            try:
                self.console.write(x)
            except Exception:
                pass

    def flush(self):
        self.f.flush()


def trim_log():
    if LOG.exists() and LOG.stat().st_size > 2_000_000:
        LOG.write_text(LOG.read_text(encoding="utf-8", errors="ignore")[-500_000:], encoding="utf-8")


# --------------------------------------------------------------------------- the hourly run


def do_run(force_assignment: str | None = None, force_all: bool = False, changes: bool = False,
           unsaved: bool = False, only: list[str] | None = None) -> str:
    s = load_settings()
    if not s.get("assignments") or not s.get("token"):
        return "Nothing to do yet: no assignments chosen."
    if lock_active():
        return "Another capture is still running."
    LOCK.write_text(str(os.getpid()))
    trim_log()
    old_out = sys.stdout
    sys.stdout = Tee(LOG)
    try:
        print(f"\n----- {dt.datetime.now().strftime('%Y-%m-%d %H:%M')} -----", flush=True)
        point_core_at_app(s)
        args = argparse.Namespace(out=None, upload_manifest=False, force=bool(force_assignment) or force_all,
                                  unsaved=unsaved, assignment=[force_assignment] if force_assignment else only)
        if changes:
            changed = asyncio.run(snapshot.check_changes(args)) or []
            if changed:
                notify(f"{len(changed)} StoryMap(s) changed after the snapshot", ", ".join(changed)[:200])
                return f"Done. {len(changed)} changed since their snapshot: {', '.join(changed)}. Their new versions were saved as extra PDFs and flagged in the spreadsheet."
            return "Done. No saved story has changed since its snapshot."
        before, drafts_before = count_captured(), draft_files()
        asyncio.run(snapshot.run(args))
        new, drafts = count_captured() - before, len(draft_files() - drafts_before)
        if new > 0:
            notify(f"Saved {new} StoryMap PDF{'s' if new != 1 else ''}", str(snapshot.OUTPUT))
        extra = f" {drafts} draft(s) saved in Drafts folders (deadline not reached yet)." if drafts > 0 else ""
        return f"Done. {new} new PDF(s).{extra}"
    except SystemExit as e:
        print(f"Stopped: {e}", flush=True)
        return f"Stopped: {e}"
    except Exception as e:
        traceback.print_exc(file=sys.stdout)
        return f"Error: {e}"
    finally:
        sys.stdout = old_out
        LOCK.unlink(missing_ok=True)


def _pid_alive(pid: int) -> bool:
    if IS_WIN:
        import ctypes

        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def lock_active() -> bool:
    """Is a save running right now? (A lock left by a process that was killed doesn't count.)"""
    try:
        if time.time() - LOCK.stat().st_mtime > 3 * 3600:
            return False
        return _pid_alive(int(LOCK.read_text().strip() or 0))
    except (OSError, ValueError):
        return False


def _state() -> dict:
    p = HOME / "captured.json"
    try:
        return json.loads(p.read_text() or "{}") if p.exists() else {}
    except (OSError, ValueError):
        return {}


def count_captured() -> int:
    return sum(1 for a in _state().values() for e in a.values() if e.get("status") == "captured")


def draft_files() -> set:  # drafts are dated, so each new one has a new file name
    return {e.get("draft_file") for a in _state().values() for e in a.values() if e.get("draft_file")}


def notify(title: str, msg: str):
    try:
        if IS_MAC:
            subprocess.run(["osascript", "-e", f'display notification {json.dumps(msg)} with title {json.dumps(title)}'],
                           timeout=10, capture_output=True)
    except Exception:
        pass


# --------------------------------------------------------------------------- deadline timers (launchd / Task Scheduler)
# Automatic saving is optional. When it's on, the computer gets one timer per assignment deadline
# (deadline + the chosen minutes); nothing runs between deadlines. A timer missed because the
# computer was asleep or off runs as soon as it's back: macOS fires a missed calendar timer on
# wake and this agent runs at login; Windows runs it as soon as possible (StartWhenAvailable).
# Each run saves only assignments whose deadline passed and that the timers haven't handled yet,
# so a deadline is handled once. Late submissions and extensions are left to "Save unsaved now".

WATCH_DAYS = 14


def own_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, str(Path(__file__).resolve())]


def schedule_problem() -> str | None:
    exe = own_command()[0]
    if IS_MAC and ("AppTranslocation" in exe or "/Volumes/" in exe or "/Downloads/" in exe):
        return "Move StoryMap Snapshot into your Applications folder (drag it there in Finder) and open it from there, then turn automatic saving on."
    if IS_WIN and "\\Downloads\\" in exe:
        return "Move the StoryMap Snapshot folder out of Downloads (e.g. to Documents) and open it from there, then turn automatic saving on."
    return None


FAKE_SCHEDULE = bool(os.environ.get("SNAPSHOT_FAKE_SCHEDULE"))  # for testing: write the file, don't install it


def plist_path(label: str = LAUNCH_LABEL) -> Path:
    if FAKE_SCHEDULE:
        return HOME / f"{label}.plist"
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def parse_due(v) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(str(v).replace("Z", "+00:00")) if v else None
    except ValueError:
        return None


def due_dates(a: dict) -> list[str]:
    """Every deadline of an assignment: the main one plus section/student overrides from Canvas."""
    return a.get("due_dates") or ([a["due_at"]] if a.get("due_at") else [])


def refresh_deadlines(s: dict) -> bool:
    """Ask Canvas for each chosen assignment's current deadlines (they may have moved)."""
    changed = False
    for a in s.get("assignments", []):
        m = snapshot.ASSIGNMENT_URL_RE.search(a.get("url", ""))
        if not m or not s.get("token"):
            continue
        try:
            info = canvas_get(s, f"/courses/{m.group(1)}/assignments/{m.group(2)}?include[]=all_dates")
        except Exception as e:
            print(f"Couldn't read the deadline of {a.get('name', a['url'])}: {e}", flush=True)
            continue
        dates = sorted({d for d in [info.get("due_at")] + [x.get("due_at") for x in info.get("all_dates") or []] if d})
        if info.get("due_at") != a.get("due_at") or dates != a.get("due_dates"):
            a["due_at"], a["due_dates"], changed = info.get("due_at"), dates, True
    if changed:
        save_settings(s)
    return changed


RETRIES = (0, 60, 180)  # minutes after the first save: try again for stories that failed (no network yet, etc.)


def _fire_times(s: dict, a: dict) -> list[tuple[str, dt.datetime]]:
    """(deadline, first save time) for each of the assignment's deadlines."""
    delay = dt.timedelta(minutes=int(s.get("delay_minutes", 60)))
    return [(d, parse_due(d) + delay) for d in due_dates(a) if parse_due(d)]


def _ceil_minute(t: dt.datetime) -> dt.datetime:
    # a timer that fires before the deadline (+ minutes) would find nothing to do
    return (t + dt.timedelta(seconds=59, microseconds=999999)).astimezone().replace(second=0, microsecond=0)


def upcoming_saves(s: dict) -> list[dict]:
    """First save time of each deadline still to come, in local time (what the page shows)."""
    now = dt.datetime.now(dt.timezone.utc)
    out = [{"at": _ceil_minute(t), "name": a.get("name", "")}
           for a in s.get("assignments", []) for _, t in _fire_times(s, a) if t > now]
    return sorted(out, key=lambda x: x["at"])


def timer_times(s: dict) -> list[dt.datetime]:
    """Every timer to set: each deadline's first save and its retries, still to come."""
    now = dt.datetime.now(dt.timezone.utc)
    times = {_ceil_minute(t + dt.timedelta(minutes=r)) for a in s.get("assignments", [])
             for _, t in _fire_times(s, a) for r in RETRIES if t + dt.timedelta(minutes=r) > now}
    return sorted(times)


def _done(a: dict) -> set:
    return set(a.get("auto_done") or []) | ({a["auto_done_for"]} if a.get("auto_done_for") else set())


def pending_assignments(s: dict) -> list[tuple[dict, list[tuple[str, dt.datetime]]]]:
    """Assignments with a deadline (+ minutes) that has passed but that no timer has finished yet."""
    now = dt.datetime.now(dt.timezone.utc)
    out = []
    for a in s.get("assignments", []):
        due = [(d, t) for d, t in _fire_times(s, a) if t <= now < t + dt.timedelta(days=WATCH_DAYS) and d not in _done(a)]
        if due:
            out.append((a, due))
    return out


def _timer_spec(s: dict) -> list[str]:
    return [t.strftime("%Y-%m-%dT%H:%M") for t in timer_times(s)] + [" ".join(own_command())]


def _run_quiet(cmd: list[str]):
    return subprocess.run(cmd, capture_output=True, text=True, **NO_WINDOW)


def _task_xml(times: list[dt.datetime]) -> str:
    from xml.sax.saxutils import escape

    cmd = own_command()
    args = " ".join(f'"{c}"' for c in cmd[1:] + ["--auto"]) if len(cmd) > 1 else "--auto"
    triggers = "".join(f"<TimeTrigger><StartBoundary>{t.strftime('%Y-%m-%dT%H:%M:00')}</StartBoundary>"
                       "<Enabled>true</Enabled></TimeTrigger>" for t in times)
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>StoryMap Snapshot: saves StoryMap PDFs shortly after each assignment deadline.</Description></RegistrationInfo>
  <Triggers>{triggers}</Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT3H</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author"><Exec><Command>{escape(cmd[0])}</Command><Arguments>{escape(args)}</Arguments></Exec></Actions>
</Task>
"""


def timers_install(s: dict, force: bool = False) -> bool:
    """Set (or reset) the deadline timers. Returns True if they were (re)installed."""
    if not s.get("auto_save"):
        timers_remove()
        return False
    spec = _timer_spec(s)
    if not force and s.get("installed_timers") == spec and timers_present():
        return False
    try:
        problem = schedule_problem()
        if problem:
            raise RuntimeError(problem)
        if IS_MAC and lock_active():  # resetting the timer would stop the save that is running now
            raise RuntimeError("A save is running right now. Try again in a few minutes.")
        _install(timer_times(s))
    except Exception as e:
        s["timer_error"] = str(e)
        save_settings(s)
        raise
    s["installed_timers"] = spec
    s.pop("timer_error", None)
    save_settings(s)
    return True


def _install(times: list[dt.datetime]):
    if IS_MAC:
        import plistlib

        p = plist_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        plist = {"Label": LAUNCH_LABEL, "ProgramArguments": own_command() + ["--auto"],
                 "RunAtLoad": True,  # at login: catch up on a deadline missed while the computer was off
                 "StandardOutPath": str(HOME / "schedule-output.txt"), "StandardErrorPath": str(HOME / "schedule-output.txt"),
                 "ProcessType": "Background",
                 "AbandonProcessGroup": True}  # let the timer reset itself after a run (see after_auto_run)
        if times:
            plist["StartCalendarInterval"] = [{"Month": t.month, "Day": t.day, "Hour": t.hour, "Minute": t.minute} for t in times]
        if os.environ.get("SNAPSHOT_APP_HOME"):
            plist["EnvironmentVariables"] = {"SNAPSHOT_APP_HOME": os.environ["SNAPSHOT_APP_HOME"]}
        if not FAKE_SCHEDULE:
            _run_quiet(["launchctl", "bootout", f"gui/{os.getuid()}", str(p)])
        p.write_bytes(plistlib.dumps(plist))
        if not FAKE_SCHEDULE:
            r = _run_quiet(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(p)])
            if r.returncode != 0:
                raise RuntimeError(f"launchctl: {r.stderr.strip()}")
    elif IS_WIN:
        if not times:  # nothing to wait for: no task (Task Scheduler wants a trigger to be useful)
            _remove_windows_task()
        else:
            xml = HOME / "timers.xml"
            xml.write_bytes(_task_xml(times).encode("utf-16"))
            if not FAKE_SCHEDULE:
                r = _run_quiet(["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(xml), "/F"])
                if r.returncode != 0:
                    raise RuntimeError(r.stderr.strip() or r.stdout.strip())
    else:
        raise RuntimeError("Automatic saving works on Mac and Windows only.")


def _remove_windows_task():
    if not FAKE_SCHEDULE:
        _run_quiet(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])
    (HOME / "timers.xml").unlink(missing_ok=True)


def timers_remove():
    if IS_MAC:
        for label in (LAUNCH_LABEL, OLD_HOURLY_LABEL if not _TEST else None):
            if label and plist_path(label).exists():
                if not FAKE_SCHEDULE:
                    _run_quiet(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist_path(label))])
                plist_path(label).unlink(missing_ok=True)
    elif IS_WIN:
        _remove_windows_task()


def timers_present() -> bool:
    if IS_MAC:
        return plist_path().exists()
    if IS_WIN:
        return (HOME / "timers.xml").exists() if FAKE_SCHEDULE else _run_quiet(["schtasks", "/Query", "/TN", TASK_NAME]).returncode == 0
    return False


def migrate_schedule(s: dict):
    """Older versions checked every hour. Replace that with deadline timers, once, keeping it 'on'."""
    if s.get("schedule_version") == 2 or lock_active():  # if a save is running, do it next time
        return
    had_hourly = False
    if IS_MAC and not _TEST:
        old = plist_path(OLD_HOURLY_LABEL)
        if old.exists():
            had_hourly = True
            if not FAKE_SCHEDULE:
                _run_quiet(["launchctl", "bootout", f"gui/{os.getuid()}", str(old)])
            old.unlink(missing_ok=True)
    elif IS_WIN and not _TEST:
        had_hourly = _run_quiet(["schtasks", "/Query", "/TN", TASK_NAME]).returncode == 0  # replaced below
    s["schedule_version"] = 2
    if had_hourly:
        s["auto_save"] = True
        now = dt.datetime.now(dt.timezone.utc)
        for a in s.get("assignments", []):  # the hourly check already handled deadlines that passed
            a["auto_done"] = sorted(_done(a) | {d for d, t in _fire_times(s, a) if t <= now})
    save_settings(s)
    if had_hourly:
        print("Replaced the hourly check with deadline timers.", flush=True)


def do_auto() -> str:
    """What a deadline timer runs: save the assignments whose deadline has just passed."""
    s = load_settings()
    if not s.get("auto_save") and s.get("schedule_version") != 2:
        s["auto_save"] = True  # started by an older version's hourly check: it was on
    if not s.get("auto_save") or not s.get("assignments") or not s.get("token"):
        return "Automatic saving is off."
    try:
        refresh_deadlines(s)
        due = pending_assignments(s)
        if not due:
            return "No deadline to handle right now."
        msg = do_run(only=[a["url"] for a, _ in due])
        if msg.startswith("Done"):
            state, now = _state(), dt.datetime.now(dt.timezone.utc)
            s = load_settings()
            by_url = {a["url"]: a for a in s.get("assignments", [])}
            for a, dues in due:
                m = snapshot.ASSIGNMENT_URL_RE.search(a["url"])
                entries = state.get(f"{m.group(1)}-{m.group(2)}", {}).values() if m else []
                failed = any(e.get("status") in ("error", "no_access") for e in entries)
                for d, t in dues:
                    # finished, unless some stories failed and a retry timer is still to come
                    if not failed or now >= t + dt.timedelta(minutes=RETRIES[-1] - 10):
                        mine = by_url.get(a["url"])
                        if mine is not None:
                            mine["auto_done"] = sorted(_done(mine) | {d})
            save_settings(s)
        return msg
    finally:
        after_auto_run()


def after_auto_run():
    """If deadlines moved, reset the timers. Not from inside this timer run (on a Mac that would stop it):
    a helper does it a few seconds after this process has ended."""
    s = load_settings()
    if not s.get("auto_save") or s.get("installed_timers") == _timer_spec(s):
        return
    try:
        flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW) if IS_WIN else 0
        subprocess.Popen(own_command() + ["--reset-timers"], start_new_session=not IS_WIN, creationflags=flags,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    except Exception as e:
        print(f"Couldn't reset the deadline timers: {e}", flush=True)


# --------------------------------------------------------------------------- Canvas helpers for the settings page


def canvas_get(s: dict, path: str, params=None) -> list | dict:
    c = snapshot.Canvas(s["canvas_url"], s["token"])
    return c.get_all(path, params) if params is not None else c.get(path)


def list_courses(s: dict) -> list[dict]:
    courses = canvas_get(s, "/courses", {"enrollment_state": "active", "include[]": "term"})
    out = []
    for c in courses:
        if not c.get("name"):
            continue
        roles = {e.get("type") for e in c.get("enrollments") or []}
        out.append({"id": c["id"], "name": c["name"], "code": c.get("course_code", ""),
                    "term": (c.get("term") or {}).get("name", ""),
                    "teaching": bool(roles & {"teacher", "ta", "designer"})})
    out.sort(key=lambda c: (not c["teaching"], c["name"]))
    return out


def list_assignments(s: dict, course_id) -> list[dict]:
    items = canvas_get(s, f"/courses/{course_id}/assignments", {"order_by": "due_at"})
    base = s["canvas_url"].rstrip("/")
    return [{"id": a["id"], "name": a["name"], "due_at": a.get("due_at"),
             "url": f"{base}/courses/{course_id}/assignments/{a['id']}",
             "likely": "online_url" in (a.get("submission_types") or []) or "story" in a["name"].lower()}
            for a in items]


def onedrive_suggestions() -> list[str]:
    """Folders that look like synced SharePoint/OneDrive libraries."""
    roots = []
    if IS_MAC:
        cs = Path.home() / "Library" / "CloudStorage"
        if cs.exists():
            roots = [p for p in cs.iterdir() if p.name.startswith("OneDrive")]
    elif IS_WIN:
        home = Path.home()
        roots = [p for p in home.iterdir() if p.is_dir() and (p.name.startswith("OneDrive") or (p / "desktop.ini").exists() and " - " not in p.name and p.name not in ("Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos", "Favorites", "Links", "Contacts", "Searches", "Saved Games"))]
    out = []
    for r in roots:
        out.append(str(r))
        try:
            out += [str(p) for p in sorted(r.iterdir()) if p.is_dir() and not p.name.startswith(".")][:15]
        except OSError:
            pass
    return out[:30]


# Windows keeps a program that isn't in front from putting a window in front, so without an owner
# window that stays on top, the folder picker opens behind the browser and seems to do nothing.
# The output is sent as UTF-8 so folder names with accents survive.
WIN_FOLDER_PS = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
                 "Add-Type -AssemblyName System.Windows.Forms;"
                 "$o=New-Object System.Windows.Forms.Form -Property @{TopMost=$true};"
                 "$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
                 "$d.Description='Where should the StoryMap PDFs go?';"
                 "$d.ShowNewFolderButton=$true;"
                 "if($d.ShowDialog($o) -eq 'OK'){[Console]::Out.Write($d.SelectedPath)};"
                 "$o.Dispose()")
PICKER_LOCK = threading.Lock()


def choose_folder_dialog() -> str | None:
    if not PICKER_LOCK.acquire(blocking=False):
        return None  # one is already open
    try:
        return _choose_folder_dialog()
    finally:
        PICKER_LOCK.release()


def _choose_folder_dialog() -> str | None:
    try:
        if IS_MAC:
            r = subprocess.run(["osascript", "-e", 'POSIX path of (choose folder with prompt "Where should the StoryMap PDFs go?")'],
                               capture_output=True, text=True, timeout=600)
            return r.stdout.strip() or None
        if IS_WIN:
            r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", WIN_FOLDER_PS], capture_output=True,
                               timeout=600, **NO_WINDOW)
            return r.stdout.decode("utf-8", "replace").strip() or None
    except Exception:
        return None
    return None


def manifest_summary(s: dict) -> list[dict]:
    """Per-assignment counts for the status panel."""
    p = HOME / "captured.json"
    st = json.loads(p.read_text() or "{}") if p.exists() else {}
    out = []
    for a in s.get("assignments", []):
        m = snapshot.ASSIGNMENT_URL_RE.search(a["url"])
        key = f"{m.group(1)}-{m.group(2)}" if m else ""
        entries = st.get(key, {}).values()
        counts = {}
        for e in entries:
            counts[e.get("status", "?")] = counts.get(e.get("status", "?"), 0) + 1
            if e.get("updates"):
                counts["changed_since_snapshot"] = counts.get("changed_since_snapshot", 0) + 1
        out.append({"name": a.get("name", a["url"]), "course": a.get("course", ""), "due_at": a.get("due_at"), "counts": counts})
    return out


# --------------------------------------------------------------------------- settings web page


TOKEN = secrets.token_urlsafe(16)  # stops other websites from talking to this local page
LOGIN_STATUS = {"state": "idle", "message": ""}
JOB_STATUS = {"state": "idle", "message": ""}
LAST_SEEN = [time.time()]
BYE_AT = [0.0]  # when the settings tab said it was closing
UI_FILE = HOME / "ui.json"  # where a running settings page can be found, so a second launch reuses it


def arcgis_status() -> str:
    p = SESSION_ENC
    if not p.exists():
        return "none"
    age_days = (time.time() - p.stat().st_mtime) / 86400
    return "saved" if age_days < 13 else "probably_expired"


def page_state() -> dict:
    s = load_settings()
    last = ""
    if LOG.exists():
        lines = LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
        last = "\n".join(lines[-40:])
    return {
        "settings": {**s, "token": "", "has_token": bool(s.get("token"))},
        "auto_on": bool(s.get("auto_save")), "schedule_problem": schedule_problem(), "timer_error": s.get("timer_error", ""),
        "upcoming": [{"at": x["at"].strftime("%a %b %-d, %-I:%M %p") if not IS_WIN else x["at"].strftime("%a %b %d, %I:%M %p"),
                      "name": x["name"]} for x in upcoming_saves(s)],
        "browser": detect_browser_channel(), "os": "mac" if IS_MAC else "windows" if IS_WIN else "other",
        "arcgis": arcgis_status(), "arcgis_saved_at": dt.datetime.fromtimestamp(SESSION_ENC.stat().st_mtime).strftime("%b %d") if SESSION_ENC.exists() else "",
        "login": LOGIN_STATUS, "job": JOB_STATUS, "log": last, "summary": manifest_summary(s),
        "suggestions": onedrive_suggestions(), "home": str(HOME),
    }


def start_login():
    LOGIN_STATUS.update(state="running", message="A browser window opened. Sign in there; it closes by itself when you're done.")

    def work():
        try:
            state = asyncio.run(snapshot.interactive_login(channel=detect_browser_channel()))
            if state:
                save_session(state)
                LOGIN_STATUS.update(state="done", message="Signed in. Saved for about two weeks.")
            else:
                LOGIN_STATUS.update(state="error", message="Sign-in wasn't finished. Try again.")
        except Exception as e:
            LOGIN_STATUS.update(state="error", message=f"Couldn't open the sign-in window: {e}")

    threading.Thread(target=work, daemon=True).start()


def start_job(kind: str, arg: str | None = None):
    if JOB_STATUS["state"] == "running":
        return
    JOB_STATUS.update(state="running", message="Working… this can take a few minutes.")

    def work():
        try:
            if kind == "test":
                s = load_settings()
                point_core_at_app(s)
                out = HOME / "test" / "test_capture.pdf"  # not in the shared folder
                cfg = snapshot.load_config()

                async def go():
                    from playwright.async_api import async_playwright
                    async with async_playwright() as p:
                        browser, context, _ = await snapshot.new_browser(p, cfg)
                        res = await snapshot.capture(context, arg, out, dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), cfg)
                        await browser.close()
                        return res

                res = asyncio.run(go())
                if res["status"] == "captured":
                    JOB_STATUS.update(state="done", message=f"Test PDF saved: {out}" + (f" ({res['note']})" if res["note"] else ""))
                    open_path(out)
                else:
                    JOB_STATUS.update(state="error", message=f"Couldn't capture it: {res['note']}")
            else:
                msg = (do_auto() if kind == "auto" else
                       do_run(unsaved=(kind == "unsaved"), changes=(kind == "changes")))
                ok = msg.startswith(("Done", "Nothing", "No deadline", "Automatic saving is off"))
                JOB_STATUS.update(state="done" if ok else "error", message=msg)
        except Exception as e:
            JOB_STATUS.update(state="error", message=f"{type(e).__name__}: {e}")

    threading.Thread(target=work, daemon=True).start()


def open_path(p: Path):
    try:
        if IS_MAC:
            subprocess.run(["open", str(p)])
        elif IS_WIN:
            os.startfile(str(p))  # type: ignore[attr-defined]
    except Exception:
        pass


def guide_html() -> str:
    """APP-GUIDE.md, shipped inside the app, as a page."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    try:
        text = (base / "APP-GUIDE.md").read_text(encoding="utf-8")
        import re

        import markdown

        # this markdown flavour needs a blank line before a list
        text = re.sub(r"(?m)^((?![-*] |\d+\. |\s*$).+)\n(?=[-*] |\d+\. )", r"\1\n\n", text)
        body = markdown.markdown(text, extensions=["tables", "sane_lists", "toc"])
    except Exception as e:
        body = f"<p>The guide couldn't be loaded ({e}).</p>"
    css = PAGE[PAGE.index("<style>"):PAGE.index("</style>") + 8]
    extra = ("<style>main{line-height:1.6}h1{margin-bottom:12px}h2{font-size:19px;margin:32px 0 8px;display:block}"
             "h2,h3{scroll-margin-top:16px}h3{font-size:16px;margin:22px 0 6px}table{border-collapse:collapse;width:100%;font-size:14px;margin:8px 0}"
             "th,td{border:1px solid var(--line);padding:7px 9px;text-align:left;vertical-align:top}th{background:#eef1f6}"
             "blockquote{margin:12px 0;padding:8px 14px;border-left:3px solid var(--line);color:var(--muted)}"
             "code{background:#eef1f6;padding:1px 5px;border-radius:4px;font-size:13px}hr{border:0;border-top:1px solid var(--line);margin:28px 0}"
             ".back{display:inline-block;margin-bottom:18px}</style>")
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>StoryMap Snapshot: guide</title>{css}{extra}</head>'
            f'<body><main><a class="back" href="/?k={TOKEN}">← Back to settings</a>{body}'
            f'<p><a href="/?k={TOKEN}">← Back to settings</a></p></main></body></html>')


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code: int, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode())

    def do_GET(self):
        LAST_SEEN[0] = time.time()
        if self.path == f"/?k={TOKEN}" or self.path == f"/index.html?k={TOKEN}":
            return self._send(200, PAGE.replace("__TOKEN__", TOKEN).encode(), "text/html; charset=utf-8")
        if self.path == f"/guide?k={TOKEN}":
            return self._send(200, guide_html().encode(), "text/html; charset=utf-8")
        if self.path == f"/api/state?k={TOKEN}":
            return self._json(page_state())
        self._send(404, b"Not found", "text/plain")

    def do_POST(self):
        if self.path == f"/api/bye?k={TOKEN}":  # the tab is closing (sent with navigator.sendBeacon)
            BYE_AT[0] = time.time()
            return self._send(204, b"", "text/plain")
        LAST_SEEN[0] = time.time()
        if self.headers.get("X-Key") != TOKEN:
            return self._send(403, b"forbidden", "text/plain")
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        try:
            return self._json(self.route(self.path, body))
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            msg = "Canvas didn't accept the token. Check you copied all of it." if code == 401 else f"Canvas error {code}"
            return self._json({"error": msg}, 400)
        except (Exception, SystemExit) as e:  # snapshot.py signals bad settings with SystemExit
            return self._json({"error": str(e)}, 400)

    def route(self, path: str, b: dict):
        s = load_settings()
        if path == "/api/canvas/courses":
            if b.get("canvas_url"):
                s["canvas_url"] = b["canvas_url"].strip().rstrip("/")
            if b.get("token"):
                s["token"] = b["token"].strip()
            if not s.get("token"):
                raise ValueError("Paste your Canvas token first.")
            courses = list_courses(s)
            save_settings(s)  # token works: keep it
            return {"courses": courses}
        if path == "/api/canvas/assignments":
            return {"assignments": list_assignments(s, b["course_id"])}
        if path == "/api/save":
            for k in ("folder", "filename"):
                if k in b:
                    s[k] = b[k]
            if "folder" in b:  # Windows' "Copy as path" adds quotes
                s["folder"] = str(b["folder"] or "").strip().strip('"').strip()
            if "delay_minutes" in b:
                s["delay_minutes"] = max(0, int(b["delay_minutes"]))
            if "assignments" in b:
                old = {a["url"]: a for a in s.get("assignments", [])}
                # the page only says which assignments; keep what the app itself knows (deadlines from Canvas,
                # which deadlines the timers finished), which may be newer than the page's copy
                s["assignments"] = [{**a, **old[a["url"]], "name": a.get("name", old[a["url"]].get("name"))}
                                    if a.get("url") in old else a for a in b["assignments"]]
            save_settings(s)
            if s.get("auto_save"):
                try:
                    timers_install(s)
                except Exception as e:  # shown on the page via schedule_problem / the log
                    print(f"Couldn't update the deadline timers: {e}", flush=True)
            return {"ok": True}
        if path == "/api/choose-folder":
            return {"folder": choose_folder_dialog()}
        if path == "/api/schedule":
            if b.get("on"):
                if not s.get("assignments"):
                    raise ValueError("Choose at least one assignment first.")
                if not s.get("folder"):
                    raise ValueError("Choose a folder for the PDFs first.")
                if not detect_browser_channel():
                    raise ValueError("Install Google Chrome or Microsoft Edge first; the app uses it to make the PDFs.")
                problem = schedule_problem()
                if problem:
                    raise ValueError(problem)
                refresh_deadlines(s)
                now = dt.datetime.now(dt.timezone.utc)
                for a in s.get("assignments", []):  # turning it on now doesn't reach back to past deadlines
                    a["auto_done"] = sorted(_done(a) | {d for d, t in _fire_times(s, a) if t <= now})
                s["auto_save"] = True
                save_settings(s)
                timers_install(s, force=True)  # raises if it can't; the page shows why
            else:
                s["auto_save"] = False
                save_settings(s)
                timers_remove()
            return {"ok": True}
        if path == "/api/login":
            start_login()
            return {"ok": True}
        if path == "/api/run-now":
            start_job("changes" if b.get("changes") else "unsaved")
            return {"ok": True}
        if path == "/api/test-url":
            if not b.get("url"):
                raise ValueError("Paste a StoryMap link to test.")
            start_job("test", b["url"].strip())
            return {"ok": True}
        if path == "/api/open-folder":
            open_path(Path(os.path.expanduser(s.get("folder") or str(HOME / "PDFs"))))
            return {"ok": True}
        if path == "/api/open-log":
            open_path(LOG if LOG.exists() else HOME)
            return {"ok": True}
        if path == "/api/quit":
            threading.Thread(target=lambda: (time.sleep(0.5), quit_app()), daemon=True).start()
            return {"ok": True}
        raise ValueError("unknown action")


def forget_ui_file():
    try:
        if json.loads(UI_FILE.read_text()).get("pid") == os.getpid():
            UI_FILE.unlink()
    except (OSError, ValueError):
        pass


def quit_app():
    forget_ui_file()
    os._exit(0)


def existing_page() -> str | None:
    """If this app's settings page is already running, its address."""
    try:
        info = json.loads(UI_FILE.read_text())
        url = f"http://127.0.0.1:{int(info['port'])}/?k={info['token']}"
        with urllib.request.urlopen(f"http://127.0.0.1:{int(info['port'])}/api/state?k={info['token']}", timeout=3) as r:
            return url if r.status == 200 else None
    except Exception:
        return None


def serve():
    running = existing_page()
    if running:  # opened again while it's running (e.g. its tab was closed): show that page
        if not os.environ.get("SNAPSHOT_NO_BROWSER"):
            webbrowser.open(running)
        print(f"{APP_NAME} is already running: {running}", flush=True)
        return
    httpd = ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("SNAPSHOT_APP_PORT", 0))), Handler)
    port = httpd.server_address[1]
    url = f"http://127.0.0.1:{port}/?k={TOKEN}"
    UI_FILE.write_text(json.dumps({"port": port, "token": TOKEN, "pid": os.getpid()}))
    try:
        os.chmod(UI_FILE, 0o600)
    except OSError:
        pass
    print(f"{APP_NAME} settings: {url}", flush=True)
    if not os.environ.get("SNAPSHOT_NO_BROWSER"):
        webbrowser.open(url)

    def idle_watch():
        # Quit soon after the settings tab is closed, so opening the app again starts it fresh
        # (on a Mac, opening an app that's still running only brings it to the front).
        # A reload sends "bye" and then asks again at once, so it doesn't count. A save in progress
        # is finished first. Hidden tabs may ask only once a minute, hence the 3-minute fallback.
        while True:
            time.sleep(2)
            busy = LOGIN_STATUS["state"] == "running" or JOB_STATUS["state"] == "running"
            now = time.time()
            closed = BYE_AT[0] and now - BYE_AT[0] > 8 and LAST_SEEN[0] < BYE_AT[0]
            if not busy and (closed or now - LAST_SEEN[0] > 3 * 60):
                quit_app()

    threading.Thread(target=idle_watch, daemon=True).start()
    if IS_MAC and mac_event_loop(url, httpd):
        return
    httpd.serve_forever()


def mac_event_loop(url: str, httpd) -> bool:
    """On a Mac, clicking the app (Launchpad, Dock, Finder) while it's running doesn't start it again:
    macOS sends the running app a "reopen" event instead. Listen for it and show the settings page,
    so the app opens even if its tab was closed a moment ago or is in another window."""
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyRegular
        from Foundation import NSObject
    except Exception:
        return False

    class Delegate(NSObject):
        def applicationShouldHandleReopen_hasVisibleWindows_(self, app, flag):
            LAST_SEEN[0] = time.time()  # don't quit just as it's being reopened
            BYE_AT[0] = 0
            webbrowser.open(url)
            return False

        def applicationShouldTerminate_(self, app):  # Quit in the Dock, or shutting down / logging out
            forget_ui_file()
            return 1  # NSTerminateNow

    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    nsapp = NSApplication.sharedApplication()
    nsapp.setActivationPolicy_(NSApplicationActivationPolicyRegular)
    delegate = Delegate.alloc().init()
    nsapp.setDelegate_(delegate)
    nsapp.run()
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--auto", action="store_true", help="save assignments whose deadline just passed (what the timers run)")
    ap.add_argument("--run", action="store_true", help=argparse.SUPPRESS)  # what older versions' hourly check runs
    ap.add_argument("--reset-timers", action="store_true", help=argparse.SUPPRESS)  # see after_auto_run
    a, _ = ap.parse_known_args()  # macOS may pass extra -psn_ arguments
    migrate_old_session()
    if a.reset_timers:
        time.sleep(5)  # let the timer run that started us finish first
        try:
            timers_install(load_settings())
        except Exception as e:
            print(f"Couldn't reset the deadline timers: {e}", flush=True)
    elif a.auto or a.run:
        print(do_auto(), flush=True)
    else:
        # Read the secrets now, while someone is looking: after an update macOS may ask once
        # whether this app may use them ("Always Allow"), and that must not happen at 1 am.
        s = load_settings()
        load_session()
        try:
            migrate_schedule(s)
            if s.get("auto_save"):
                refresh_deadlines(s)
                try:
                    reinstalled = timers_install(s)
                except Exception:
                    reinstalled = False  # shown on the page (timer_error)
                # A deadline missed while the computer was off. On a Mac, reinstalling already ran it.
                if pending_assignments(s) and not (IS_MAC and reinstalled):
                    start_job("auto")
        except Exception as e:
            print(f"Couldn't update the deadline timers: {e}", flush=True)
        serve()


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>StoryMap Snapshot</title>
<style>
:root{--ink:#1d2433;--muted:#5d6678;--line:#dfe3ea;--bg:#f6f7f9;--card:#fff;--accent:#1f5fbf;--ok:#1d7a46;--warn:#9a5b00;--bad:#b42318}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;color:var(--ink);background:var(--bg)}
main{max-width:760px;margin:0 auto;padding:32px 20px 80px}
h1{font-size:24px;margin:0 0 4px}p.lead{color:var(--muted);margin:0 0 24px}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:20px 22px;margin:0 0 16px}
h2{font-size:16px;margin:0 0 4px;display:flex;gap:10px;align-items:center}
.n{display:inline-grid;place-items:center;width:24px;height:24px;border-radius:50%;background:var(--ink);color:#fff;font-size:13px}
.hint{color:var(--muted);font-size:13.5px;margin:2px 0 12px}
label{display:block;font-weight:600;font-size:13.5px;margin:12px 0 4px}
input[type=text],input[type=password],input[type=number],select{width:100%;padding:9px 10px;border:1px solid #c9ced8;border-radius:7px;font:inherit;background:#fff}
input[type=number]{width:110px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.row>input{flex:1}
button{font:inherit;padding:8px 14px;border-radius:7px;border:1px solid #c9ced8;background:#fff;cursor:pointer;white-space:nowrap}
button.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
button:disabled{opacity:.5;cursor:default}
.list{border:1px solid var(--line);border-radius:8px;max-height:280px;overflow:auto;margin-top:8px}
.item{display:flex;gap:10px;align-items:flex-start;padding:8px 10px;border-top:1px solid var(--line)}.item:first-child{border-top:0}
.item small{color:var(--muted);display:block}
.chosen .item{justify-content:space-between;align-items:center}
.pill{font-size:12px;padding:2px 8px;border-radius:99px;background:#eef1f6;color:var(--muted)}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
.status{font-size:14px;margin-top:10px}
details{margin-top:10px}summary{cursor:pointer;color:var(--muted);font-size:13.5px}
pre{background:#0f1420;color:#d7deea;padding:12px;border-radius:8px;font-size:12px;max-height:260px;overflow:auto;white-space:pre-wrap}
.big{font-size:16px;padding:11px 18px}
a{color:var(--accent)}
.foot{display:flex;justify-content:space-between;align-items:center;color:var(--muted);font-size:13px}
</style></head><body><main>
<div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px"><h1>StoryMap Snapshot</h1><a id="guidelink" href="#" target="_blank" style="white-space:nowrap">Setup guide ↗</a></div>
<p class="lead">Saves a PDF of each student's StoryMap, so you keep the version they submitted even if they edit it later.</p>

<section id="s1"><h2><span class="n">1</span> Connect to Canvas</h2>
<p class="hint">In Canvas: <b>Account → Settings → + New Access Token</b>. Set its expiry date after the end of term, then copy the token and paste it here. It stays on this computer.</p>
<label for="token">Canvas access token <span id="tokSaved" class="pill" hidden>saved</span></label>
<div class="row"><input id="token" type="password" placeholder="Paste token" autocomplete="off"><button id="connect" class="primary">Connect</button></div>
<details><summary>Different Canvas address?</summary><label for="curl">Canvas address</label><input id="curl" type="text"></details>
<div id="s1msg" class="status"></div>
</section>

<section id="s2"><h2><span class="n">2</span> Choose the StoryMap assignments</h2>
<p class="hint">Pick a course, then tick the assignments where students submit StoryMap links. Assignments from several courses can be watched at once.</p>
<select id="course" disabled><option>Connect to Canvas first</option></select>
<div id="alist" class="list" hidden></div>
<label>Watching</label>
<div id="chosen" class="list chosen"><div class="item"><small>No assignments yet.</small></div></div>
</section>

<section id="s3"><h2><span class="n">3</span> Where should the PDFs go?</h2>
<p class="hint">For SharePoint: open the SharePoint folder in your browser and click <b>Sync</b> (or <b>Add shortcut to My files</b>). It then appears on this computer under OneDrive. Choose that folder here. A subfolder is made for each course and assignment.</p>
<div class="row"><input id="folder" type="text" placeholder="Choose a folder"><button id="browse">Choose…</button></div>
<div id="folderMsg" class="status"></div>
<div id="sugg"></div>
<label for="delay">Minutes after the deadline for automatic saving (step 5)</label>
<input id="delay" type="number" min="0" step="5">
<label for="fname">File name</label>
<select id="fname"><option value="{name}_{section}">Jane-Doe_103.pdf (name_section)</option><option value="{last_first}_{section}">Doe-Jane_103.pdf (last name first)</option><option value="{section}_{name}">103_Jane-Doe.pdf (section_name)</option></select>
</section>

<section id="s4"><h2><span class="n">4</span> Sign in to ArcGIS <span class="pill">only if stories aren't public</span></h2>
<p class="hint">If students share stories only with Harvard, the app has to sign in as you to see them. A sign-in lasts about two weeks, so <b>sign in again the day before each deadline</b>.</p>
<div class="row"><button id="login">Sign in to ArcGIS</button><span id="arcgis" class="status"></span></div>
</section>

<section id="s5"><h2><span class="n">5</span> Save the PDFs</h2>
<p class="hint"><b>Save unsaved now</b> saves a PDF of every submitted story that hasn't been saved yet. Students whose deadline hasn't come yet get a <b>draft</b> in a <b>Drafts</b> folder; they still need saving after the deadline. After the deadline, use it again for late submissions and students with extensions.</p>
<div class="row"><button id="unsaved" class="primary big">Save unsaved now</button><button id="openfolder">Open PDF folder</button></div>
<div id="jobmsg" class="status"></div>
<h2 style="margin-top:22px;font-size:15px">Automatic saving at the deadline <span class="pill">optional</span></h2>
<p class="hint">When it's on, the computer saves everyone the chosen minutes after each assignment's deadline (step 3). Nothing runs between deadlines. If the computer is asleep or off then, it saves as soon as it's back; the spreadsheet flags anyone who edited after the deadline. Students with a later deadline or a late submission are left for <b>Save unsaved now</b>.</p>
<div class="row"><button id="schedule">Turn on automatic saving</button><button id="off" hidden>Turn off</button><span id="schedState" class="status"></span></div>
<div id="upcoming" class="hint" style="margin-top:8px"></div>
<div id="schedMsg" class="status"></div>
<details><summary>Test one StoryMap link</summary>
<div class="row" style="margin-top:8px"><input id="testurl" type="text" placeholder="https://storymaps.arcgis.com/stories/…"><button id="test">Make test PDF</button></div>
</details>
</section>

<section id="s6"><h2>Before grading: check for changes</h2>
<p class="hint">Looks at the live StoryMap of every student who has already been saved. If a student republished it after their PDF was made, the app:</p>
<ul class="hint" style="margin-top:-6px"><li>saves the new version as an extra PDF (<b>…_updated-<i>date</i>.pdf</b>) and keeps the deadline PDF unchanged</li>
<li>marks them <b>YES</b> under <b>changed_since_snapshot</b> and <b>edited_after_deadline</b> in the spreadsheet (<b>_manifest.csv</b>) in each assignment folder.</li></ul>
<p class="hint">Run it just before grading. Graders can then read the live stories in ArcGIS and only need the deadline PDF for students marked YES. It takes about a minute per 20 students.</p>
<button id="changes" class="primary">Check for changes</button>
<div id="changemsg" class="status"></div>
</section>

<section id="s7"><h2>Status</h2>
<p class="hint"><a id="resultslink" href="#" target="_blank">How to read the results ↗</a></p>
<div id="summary" class="hint">Nothing captured yet.</div>
<details><summary>Activity log</summary><pre id="log">No activity yet.</pre></details>
</section>
<div class="foot"><span id="where"></span><button id="quit">Close app</button></div>
</main>
<script>
const K="__TOKEN__";
const $=id=>document.getElementById(id);
document.getElementById("guidelink").href="/guide?k="+K;
document.getElementById("resultslink").href="/guide?k="+K+"#reading-the-results";
let S=null, chosen=[], lastJob="";
async function post(p,b={}){const r=await fetch(p,{method:"POST",headers:{"X-Key":K,"Content-Type":"application/json"},body:JSON.stringify(b)});const j=await r.json();if(!r.ok)throw new Error(j.error||"Something went wrong");return j}
function say(el,msg,cls=""){el.className="status "+cls;el.textContent=msg}
function fmt(d){if(!d)return"no due date";return new Date(d).toLocaleString([], {weekday:"short",month:"short",day:"numeric",hour:"numeric",minute:"2-digit"})}
function esc(s){return String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]))}

async function refresh(first){
  const r=await fetch("/api/state?k="+K);S=await r.json();const st=S.settings;
  if(first){$("curl").value=st.canvas_url;$("folder").value=st.folder||"";$("delay").value=st.delay_minutes;$("fname").value=st.filename||"{name}_{section}";chosen=st.assignments||[];drawChosen();
    if(st.has_token){$("tokSaved").hidden=false;$("token").placeholder="Saved. Paste a new one only to replace it.";loadCourses()}}
  const a=S.arcgis;$("arcgis").innerHTML=S.login.state==="running"?'<span class="warn">'+esc(S.login.message)+'</span>':S.login.state==="error"?'<span class="bad">'+esc(S.login.message)+'</span>':
    a==="saved"?'<span class="ok">Signed in ('+S.arcgis_saved_at+')</span>':a==="probably_expired"?'<span class="bad">Sign-in has probably expired; sign in again</span>':'<span>Not signed in</span>';
  $("schedState").innerHTML=S.auto_on?'<span class="ok">● On: saves after each deadline</span>':'<span>Off: save with the button above</span>';
  $("schedule").hidden=S.auto_on;$("off").hidden=!S.auto_on;
  $("upcoming").innerHTML=S.auto_on?(S.upcoming.length?"Next automatic saves:<br>"+S.upcoming.map(u=>esc(u.at)+" · "+esc(u.name)).join("<br>"):"No deadlines coming up for the chosen assignments."):"";
  if(S.schedule_problem)say($("schedMsg"),S.schedule_problem,"bad");
  else if(S.auto_on&&S.timer_error)say($("schedMsg"),"Automatic saving is on, but the timer couldn't be set: "+S.timer_error,"bad");
  if(!S.browser)say($("schedMsg"),"Install Google Chrome or Microsoft Edge; the app uses it to make the PDFs.","bad");
  if(S.job.message){const el=lastJob==="changes"?$("changemsg"):$("jobmsg");say(el,S.job.message,S.job.state==="error"?"bad":S.job.state==="done"?(/changed since/.test(S.job.message)&&!/No saved/.test(S.job.message)?"warn":"ok"):"warn")}
  $("log").textContent=S.log||"No activity yet.";
  $("where").textContent="Settings are stored in "+S.home;
  const sm=S.summary.filter(x=>Object.keys(x.counts).length);
  $("summary").innerHTML=sm.length?sm.map(x=>'<div><b>'+esc(x.name)+'</b>: '+Object.entries(x.counts).map(([k,v])=>v+" "+k.replace(/_/g," ")).join(", ")+'</div>').join(""):"Nothing saved yet.";
  if(first&&S.suggestions.length){$("sugg").innerHTML='<details><summary>OneDrive / SharePoint folders on this computer</summary><div class="list">'+S.suggestions.map(p=>'<div class="item"><a href="#" data-p="'+esc(p)+'">'+esc(p)+'</a></div>').join("")+'</div></details>';
    $("sugg").querySelectorAll("a").forEach(a=>a.onclick=e=>{e.preventDefault();$("folder").value=a.dataset.p;saveAll()})}
}
async function loadCourses(){
  try{const j=await post("/api/canvas/courses",{token:$("token").value,canvas_url:$("curl").value});
    const sel=$("course");sel.disabled=false;
    sel.innerHTML='<option value="">Choose a course…</option>'+j.courses.map(c=>'<option value="'+c.id+'" data-name="'+esc(c.code||c.name)+'">'+esc(c.name)+(c.term?" ("+esc(c.term)+")":"")+(c.teaching?"":" (student)")+'</option>').join("");
    say($("s1msg"),"Connected. "+j.courses.length+" courses found.","ok");$("token").value="";$("tokSaved").hidden=false;
  }catch(e){say($("s1msg"),e.message,"bad")}
}
$("connect").onclick=loadCourses;
$("course").onchange=async()=>{const sel=$("course"),id=sel.value;if(!id){$("alist").hidden=true;return}
  const cname=sel.selectedOptions[0].dataset.name;$("alist").hidden=false;$("alist").innerHTML='<div class="item"><small>Loading…</small></div>';
  try{const j=await post("/api/canvas/assignments",{course_id:id});
    $("alist").innerHTML=j.assignments.length?j.assignments.map(a=>'<label class="item" style="font-weight:400;margin:0"><input type="checkbox" data-url="'+esc(a.url)+'" data-name="'+esc(a.name)+'" data-due="'+(a.due_at||"")+'" data-course="'+esc(cname)+'" '+(chosen.some(c=>c.url===a.url)?"checked":"")+'><span>'+esc(a.name)+(a.likely?' <span class="pill">link submission</span>':'')+'<small>Due '+fmt(a.due_at)+'</small></span></label>').join(""):'<div class="item"><small>No assignments in this course.</small></div>';
    $("alist").querySelectorAll("input").forEach(cb=>cb.onchange=()=>{const d=cb.dataset;
      if(cb.checked){if(!chosen.some(c=>c.url===d.url))chosen.push({url:d.url,name:d.name,due_at:d.due||null,course:d.course})}else chosen=chosen.filter(c=>c.url!==d.url);
      drawChosen();post("/api/save",{assignments:chosen})});
  }catch(e){$("alist").innerHTML='<div class="item bad">'+esc(e.message)+'</div>'}};
function drawChosen(){$("chosen").innerHTML=chosen.length?chosen.map((c,i)=>'<div class="item"><span>'+esc(c.name)+'<small>'+esc(c.course||"")+" · due "+fmt(c.due_at)+'</small></span><button data-i="'+i+'">Remove</button></div>').join(""):'<div class="item"><small>No assignments yet.</small></div>';
  $("chosen").querySelectorAll("button").forEach(b=>b.onclick=()=>{chosen.splice(+b.dataset.i,1);drawChosen();post("/api/save",{assignments:chosen});$("course").onchange()})}
$("browse").onclick=async()=>{const b=$("browse");b.disabled=true;say($("folderMsg"),"A folder window is opening. If you don't see it, it may be behind this browser window. You can also paste the folder's path into the box and press Tab.","");try{const j=await post("/api/choose-folder");if(j.folder){$("folder").value=j.folder;await saveAll()}say($("folderMsg"),"","")}catch(e){say($("folderMsg"),e.message,"bad")}finally{b.disabled=false}};
$("login").onclick=async()=>{await post("/api/login");refresh()};
function saveAll(){return post("/api/save",{folder:$("folder").value.trim(),delay_minutes:$("delay").value,filename:$("fname").value,assignments:chosen})}
["folder","delay","fname"].forEach(id=>$(id).onchange=()=>saveAll().catch(e=>say($("jobmsg"),e.message,"bad")));
$("schedule").onclick=async()=>{try{await saveAll();await post("/api/schedule",{on:true});say($("schedMsg"),"On. The computer will save each assignment after its deadline, even when this page is closed.","ok")}catch(e){say($("schedMsg"),e.message,"bad")}refresh()};
$("off").onclick=async()=>{await post("/api/schedule",{on:false});say($("schedMsg"),"Turned off. Nothing is saved unless you click Save unsaved now.","warn");refresh()};
$("test").onclick=async()=>{lastJob="test";try{await saveAll();await post("/api/test-url",{url:$("testurl").value})}catch(e){say($("jobmsg"),e.message,"bad")}refresh()};
$("unsaved").onclick=async()=>{lastJob="unsaved";try{if(!$("folder").value.trim())throw new Error("Choose a folder for the PDFs first (step 3).");await saveAll();await post("/api/run-now")}catch(e){say($("jobmsg"),e.message,"bad")}refresh()};
$("changes").onclick=async()=>{lastJob="changes";try{await saveAll();await post("/api/run-now",{changes:true})}catch(e){say($("changemsg"),e.message,"bad")}refresh()};
$("openfolder").onclick=()=>post("/api/open-folder");
$("quit").onclick=async()=>{await post("/api/quit");document.body.innerHTML='<main><h1>Closed</h1><p class="lead">'+(S&&S.auto_on?"Automatic saving stays on: the computer saves each assignment after its deadline. Open the app again to change settings.":"Automatic saving is off. Open the app and click Save unsaved now to save PDFs.")+'</p></main>'};
function closedBanner(){if($("closed")||!$("log"))return;const d=document.createElement("div");d.id="closed";
  d.style.cssText="position:sticky;top:0;z-index:9;background:#fff3cd;border:1px solid #e0c36a;border-radius:8px;padding:12px 14px;margin-bottom:14px";
  d.textContent="StoryMap Snapshot has closed. To use it again, open the app again (this tab can be closed).";document.querySelector("main").prepend(d)}
refresh(true).catch(closedBanner);setInterval(()=>refresh(false).then(()=>{const c=$("closed");if(c)c.remove()}).catch(closedBanner),4000);
addEventListener("pagehide",()=>{try{navigator.sendBeacon("/api/bye?k="+K)}catch(e){}});
</script></body></html>"""


if __name__ == "__main__":
    main()
