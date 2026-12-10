#!/usr/bin/env python3
"""StoryMap Snapshot: the desktop app.

Double-click to open the settings page in your web browser. Once you press
"Save and turn on", the computer checks once an hour and saves a PDF of each
student's StoryMap shortly after their deadline, into the folder you chose
(e.g. a SharePoint library synced with OneDrive).

  StoryMap Snapshot            open the settings page
  StoryMap Snapshot --run      what the hourly schedule runs (no window)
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
LAUNCH_LABEL = "edu.storymap-snapshot.hourly"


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


def load_settings() -> dict:
    s = json.loads(SETTINGS.read_text()) if SETTINGS.exists() else {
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
    SETTINGS.write_text(json.dumps(s, indent=2))
    try:
        os.chmod(SETTINGS, 0o600)
    except OSError:
        pass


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


def do_run(force_assignment: str | None = None, force_all: bool = False, changes: bool = False) -> str:
    s = load_settings()
    if not s.get("assignments") or not s.get("token"):
        return "Nothing to do yet: no assignments chosen."
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 3 * 3600:
        return "Another capture is still running."
    LOCK.write_text(str(os.getpid()))
    trim_log()
    old_out = sys.stdout
    sys.stdout = Tee(LOG)
    try:
        print(f"\n----- {dt.datetime.now().strftime('%Y-%m-%d %H:%M')} -----", flush=True)
        point_core_at_app(s)
        args = argparse.Namespace(out=None, upload_manifest=False, force=bool(force_assignment) or force_all,
                                  assignment=[force_assignment] if force_assignment else None)
        if changes:
            changed = asyncio.run(snapshot.check_changes(args)) or []
            if changed:
                notify(f"{len(changed)} StoryMap(s) changed after the snapshot", ", ".join(changed)[:200])
                return f"Done. {len(changed)} changed since their snapshot: {', '.join(changed)}. Their new versions were saved as extra PDFs and flagged in the spreadsheet."
            return "Done. No saved story has changed since its snapshot."
        before = count_captured()
        asyncio.run(snapshot.run(args))
        new = count_captured() - before
        if new > 0:
            notify(f"Saved {new} StoryMap PDF{'s' if new != 1 else ''}", str(snapshot.OUTPUT))
        return f"Done. {new} new PDF(s)."
    except SystemExit as e:
        print(f"Stopped: {e}", flush=True)
        return f"Stopped: {e}"
    except Exception as e:
        traceback.print_exc(file=sys.stdout)
        return f"Error: {e}"
    finally:
        sys.stdout = old_out
        LOCK.unlink(missing_ok=True)


def count_captured() -> int:
    p = HOME / "captured.json"
    if not p.exists():
        return 0
    st = json.loads(p.read_text() or "{}")
    return sum(1 for a in st.values() for e in a.values() if e.get("status") == "captured")


def notify(title: str, msg: str):
    try:
        if IS_MAC:
            subprocess.run(["osascript", "-e", f'display notification {json.dumps(msg)} with title {json.dumps(title)}'],
                           timeout=10, capture_output=True)
    except Exception:
        pass


# --------------------------------------------------------------------------- schedule (launchd / Task Scheduler)


def own_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable]
    return [sys.executable, str(Path(__file__).resolve())]


def schedule_problem() -> str | None:
    exe = own_command()[0]
    if IS_MAC and ("AppTranslocation" in exe or "/Volumes/" in exe or "/Downloads/" in exe):
        return "Move StoryMap Snapshot into your Applications folder and open it from there, then turn the schedule on."
    if IS_WIN and "\\Downloads\\" in exe:
        return "Move the StoryMap Snapshot folder out of Downloads (e.g. to Documents) and open it from there, then turn the schedule on."
    return None


FAKE_SCHEDULE = bool(os.environ.get("SNAPSHOT_FAKE_SCHEDULE"))  # for testing: write the file, don't install it


def plist_path() -> Path:
    if FAKE_SCHEDULE:
        return HOME / f"{LAUNCH_LABEL}.plist"
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCH_LABEL}.plist"


def schedule_on() -> str:
    problem = schedule_problem()
    if problem:
        raise RuntimeError(problem)
    cmd = own_command() + ["--run"]
    if IS_MAC:
        import plistlib

        p = plist_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        env = {}
        if os.environ.get("SNAPSHOT_APP_HOME"):
            env["SNAPSHOT_APP_HOME"] = os.environ["SNAPSHOT_APP_HOME"]
        plist = {"Label": LAUNCH_LABEL, "ProgramArguments": cmd, "StartInterval": 3600, "RunAtLoad": False,
                 "StandardOutPath": str(HOME / "schedule-output.txt"), "StandardErrorPath": str(HOME / "schedule-output.txt"),
                 "ProcessType": "Background"}
        if env:
            plist["EnvironmentVariables"] = env
        if FAKE_SCHEDULE:
            p.write_bytes(plistlib.dumps(plist))
            return "on"
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(p)], capture_output=True)
        p.write_bytes(plistlib.dumps(plist))
        r = subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(p)], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"launchctl: {r.stderr.strip()}")
        return "on"
    if IS_WIN:
        tr = " ".join(f'"{c}"' for c in cmd)
        r = subprocess.run(["schtasks", "/Create", "/TN", APP_NAME, "/SC", "HOURLY", "/MO", "1", "/TR", tr, "/F"],
                           capture_output=True, text=True, **NO_WINDOW)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or r.stdout.strip())
        _schedule_cache.clear()
        return "on"
    raise RuntimeError("Automatic scheduling works on Mac and Windows only.")


def schedule_off():
    if IS_MAC:
        if not FAKE_SCHEDULE:
            subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(plist_path())], capture_output=True)
        plist_path().unlink(missing_ok=True)
    elif IS_WIN:
        subprocess.run(["schtasks", "/Delete", "/TN", APP_NAME, "/F"], capture_output=True, **NO_WINDOW)
    _schedule_cache.clear()


_schedule_cache: dict = {}


def schedule_is_on() -> bool:
    if IS_MAC:
        return plist_path().exists()
    if IS_WIN:
        # The settings page asks every few seconds; ask Task Scheduler at most once a minute.
        hit = _schedule_cache.get("on")
        if hit and time.time() - hit[1] < 60:
            return hit[0]
        on = subprocess.run(["schtasks", "/Query", "/TN", APP_NAME], capture_output=True, **NO_WINDOW).returncode == 0
        _schedule_cache["on"] = (on, time.time())
        return on
    return False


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


def choose_folder_dialog() -> str | None:
    try:
        if IS_MAC:
            r = subprocess.run(["osascript", "-e", 'POSIX path of (choose folder with prompt "Where should the StoryMap PDFs go?")'],
                               capture_output=True, text=True, timeout=600)
            return r.stdout.strip() or None
        if IS_WIN:
            ps = ("Add-Type -AssemblyName System.Windows.Forms;"
                  "$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
                  "$d.Description='Where should the StoryMap PDFs go?';"
                  "if($d.ShowDialog() -eq 'OK'){$d.SelectedPath}")
            r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps], capture_output=True, text=True, timeout=600,
                               **NO_WINDOW)
            return r.stdout.strip() or None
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
        "schedule_on": schedule_is_on(), "schedule_problem": schedule_problem(),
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
                msg = do_run(force_all=(kind == "force"), changes=(kind == "changes"))
                JOB_STATUS.update(state="done" if msg.startswith("Done") or msg.startswith("Nothing") else "error", message=msg)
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
            if "delay_minutes" in b:
                s["delay_minutes"] = max(0, int(b["delay_minutes"]))
            if "assignments" in b:
                s["assignments"] = b["assignments"]
            save_settings(s)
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
                schedule_on()
                start_job("run")  # check straight away, not in an hour
            else:
                schedule_off()
            return {"ok": True}
        if path == "/api/login":
            start_login()
            return {"ok": True}
        if path == "/api/run-now":
            start_job("force" if b.get("force") else "changes" if b.get("changes") else "run")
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
            threading.Thread(target=lambda: (time.sleep(0.5), os._exit(0)), daemon=True).start()
            return {"ok": True}
        raise ValueError("unknown action")


def serve():
    httpd = ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("SNAPSHOT_APP_PORT", 0))), Handler)
    url = f"http://127.0.0.1:{httpd.server_address[1]}/?k={TOKEN}"
    print(f"{APP_NAME} settings: {url}", flush=True)
    if not os.environ.get("SNAPSHOT_NO_BROWSER"):
        webbrowser.open(url)

    def idle_watch():  # quit when the settings page has been closed for a while
        while True:
            time.sleep(30)
            busy = LOGIN_STATUS["state"] == "running" or JOB_STATUS["state"] == "running"
            if not busy and time.time() - LAST_SEEN[0] > 15 * 60:
                os._exit(0)

    threading.Thread(target=idle_watch, daemon=True).start()
    httpd.serve_forever()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run", action="store_true", help="capture now (what the hourly schedule runs)")
    a, _ = ap.parse_known_args()  # macOS may pass extra -psn_ arguments
    migrate_old_session()
    if a.run:
        print(do_run())
    else:
        # Read the secrets now, while someone is looking: after an update macOS may ask once
        # whether this app may use them ("Always Allow"), and that must not happen at 1 am.
        load_settings()
        load_session()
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
.row{display:flex;gap:8px;align-items:center}.row>input{flex:1}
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
<p class="lead">Saves a PDF of each student's StoryMap shortly after their deadline, so you keep the version they submitted even if they edit it later.</p>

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
<div id="sugg"></div>
<label for="delay">Minutes after the deadline to take the snapshot</label>
<input id="delay" type="number" min="0" step="5">
<label for="fname">File name</label>
<select id="fname"><option value="{name}_{section}">Jane-Doe_103.pdf (name_section)</option><option value="{last_first}_{section}">Doe-Jane_103.pdf (last name first)</option><option value="{section}_{name}">103_Jane-Doe.pdf (section_name)</option></select>
</section>

<section id="s4"><h2><span class="n">4</span> Sign in to ArcGIS <span class="pill">only if stories aren't public</span></h2>
<p class="hint">If students share stories only with Harvard, the app has to sign in as you to see them. A sign-in lasts about two weeks, so <b>sign in again the day before each deadline</b>.</p>
<div class="row"><button id="login">Sign in to ArcGIS</button><span id="arcgis" class="status"></span></div>
</section>

<section id="s5"><h2><span class="n">5</span> Turn it on</h2>
<p class="hint">The computer checks once an hour. <b>It has to be on and awake</b> (laptop open, or set not to sleep) around each deadline. If it was asleep, it catches up when it wakes, and the spreadsheet in each folder flags anyone who edited after the deadline.</p>
<div class="row"><button id="schedule" class="primary big">Save and turn on</button><button id="off" hidden>Turn off</button><span id="schedState" class="status"></span></div>
<div id="schedMsg" class="status"></div>
<details><summary>Test or run now</summary>
<label for="testurl">Test one StoryMap link</label>
<div class="row"><input id="testurl" type="text" placeholder="https://storymaps.arcgis.com/stories/…"><button id="test">Make test PDF</button></div>
<label style="margin-top:18px">Run now instead of waiting for the hourly check</label>
<div class="item" style="padding-left:0"><button id="runnow">Check all assignments now</button><small style="flex:1">Does right now exactly what the hourly check does: saves a PDF for each student whose deadline (plus the minutes above) passed in the last 14 days and who hasn't been saved yet. Students whose deadline hasn't come are left until it does.</small></div>
<div class="item" style="padding-left:0"><button id="force">Capture everyone now</button><small style="flex:1">Saves every submitted story right now, ignoring deadlines. Use it for a past assignment or to try the app. These PDFs show the stories as they are today, and those students count as done, so they won't be saved again at the deadline.</small></div>
<div class="row" style="margin-top:10px"><button id="openfolder">Open PDF folder</button></div>
<div id="jobmsg" class="status"></div>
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
  $("schedState").innerHTML=S.schedule_on?'<span class="ok">● On: checking every hour</span>':'<span>Off</span>';
  $("schedule").textContent=S.schedule_on?"Save changes":"Save and turn on";$("off").hidden=!S.schedule_on;
  if(S.schedule_problem)say($("schedMsg"),S.schedule_problem,"bad");
  if(!S.browser)say($("schedMsg"),"Install Google Chrome or Microsoft Edge; the app uses it to make the PDFs.","bad");
  if(S.job.message){const el=lastJob==="changes"?$("changemsg"):$("jobmsg");say(el,S.job.message,S.job.state==="error"?"bad":S.job.state==="done"?(/changed since/.test(S.job.message)&&!/No saved/.test(S.job.message)?"warn":"ok"):"warn")}
  $("log").textContent=S.log||"No activity yet.";
  $("where").textContent="Settings are stored in "+S.home;
  const sm=S.summary.filter(x=>Object.keys(x.counts).length);
  $("summary").innerHTML=sm.length?sm.map(x=>'<div><b>'+esc(x.name)+'</b>: '+Object.entries(x.counts).map(([k,v])=>v+" "+k.replace(/_/g," ")).join(", ")+'</div>').join(""):"Nothing captured yet. Results appear after each deadline.";
  if(first&&S.suggestions.length){$("sugg").innerHTML='<details><summary>OneDrive / SharePoint folders on this computer</summary><div class="list">'+S.suggestions.map(p=>'<div class="item"><a href="#" data-p="'+esc(p)+'">'+esc(p)+'</a></div>').join("")+'</div></details>';
    $("sugg").querySelectorAll("a").forEach(a=>a.onclick=e=>{e.preventDefault();$("folder").value=a.dataset.p})}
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
$("browse").onclick=async()=>{const j=await post("/api/choose-folder");if(j.folder)$("folder").value=j.folder};
$("login").onclick=async()=>{await post("/api/login");refresh()};
$("schedule").onclick=async()=>{try{await post("/api/save",{folder:$("folder").value.trim(),delay_minutes:$("delay").value,filename:$("fname").value,assignments:chosen});
  await post("/api/schedule",{on:true});say($("schedMsg"),"Saved. Checking now, then every hour, even when this page is closed.","ok")}catch(e){say($("schedMsg"),e.message,"bad")}refresh()};
$("off").onclick=async()=>{await post("/api/schedule",{on:false});say($("schedMsg"),"Turned off. Nothing will be captured until you turn it on again.","warn");refresh()};
$("test").onclick=async()=>{try{await post("/api/save",{folder:$("folder").value.trim()});await post("/api/test-url",{url:$("testurl").value})}catch(e){say($("jobmsg"),e.message,"bad")}refresh()};
$("runnow").onclick=async()=>{lastJob="run";try{await post("/api/save",{folder:$("folder").value.trim(),assignments:chosen});await post("/api/run-now")}catch(e){say($("jobmsg"),e.message,"bad")}refresh()};
$("force").onclick=async()=>{lastJob="force";if(!confirm("Save a PDF of every student's current story now, ignoring deadlines?"))return;try{await post("/api/save",{folder:$("folder").value.trim(),assignments:chosen});await post("/api/run-now",{force:true})}catch(e){say($("jobmsg"),e.message,"bad")}refresh()};
$("changes").onclick=async()=>{lastJob="changes";try{await post("/api/save",{folder:$("folder").value.trim(),assignments:chosen});await post("/api/run-now",{changes:true})}catch(e){say($("changemsg"),e.message,"bad")}refresh()};
$("openfolder").onclick=()=>post("/api/open-folder");
$("quit").onclick=async()=>{await post("/api/quit");document.body.innerHTML='<main><h1>Closed</h1><p class="lead">'+(S&&S.schedule_on?"The hourly check keeps running in the background. Open the app again to change settings.":"The schedule is off, so nothing will be captured.")+'</p></main>'};
refresh(true);setInterval(()=>refresh(false),4000);
</script></body></html>"""


if __name__ == "__main__":
    main()
