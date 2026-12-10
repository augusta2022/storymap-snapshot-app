#!/usr/bin/env python3
"""StoryMap Snapshot Bot.

Saves a PDF of every ArcGIS StoryMap submitted to a Canvas assignment, shortly
after each student's own deadline, so you keep the version that was there at
the deadline even if the student edits the story later.

Commands
  python snapshot.py run                 capture every student whose deadline (+ delay) has passed
  python snapshot.py run --out DIR       same, but also copy PDFs into DIR (e.g. a OneDrive-synced SharePoint folder)
  python snapshot.py test-url URL        capture one URL into ./output/test (checks the setup)
  python snapshot.py login               sign in to ArcGIS once and save the session for private/org-only stories
  python snapshot.py check-login         say whether the saved ArcGIS session still works
  python snapshot.py check-changes       re-check saved stories; save + flag any republished since the snapshot
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import datetime as dt
import gzip
import io
import json
import os
import re
import shutil
import sys
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yml"
STATE_PATH = ROOT / "state" / "captured.json"
OUTPUT = ROOT / "output"
SESSION_FILE = ROOT / "arcgis_session.json"  # local only; never commit (see .gitignore)

UTC = dt.timezone.utc
STORY_RE = re.compile(
    r"https?://(?:storymaps\.arcgis\.com/(?:stories|collections|briefings)/[0-9a-f]{32}"
    r"|arcg\.is/\S+|[\w.-]*arcgis\.com/\S+)",
    re.I,
)
ANY_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.I)
BAD_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|#%~&{}\x00-\x1f]+')


def is_arcgis(url: str) -> bool:
    """Only ArcGIS pages are ever opened. Students can paste any link; others are reported, not visited."""
    from urllib.parse import urlsplit

    try:
        u = urlsplit(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme == "https" and (host == "arcg.is" or host == "arcgis.com" or host.endswith(".arcgis.com"))


async def guard_page(page):
    """Stop the tab itself from going anywhere but ArcGIS, at every step of every redirect chain.

    Playwright's page.route() only sees the first request of an HTTP redirect chain (the browser
    follows 3xx responses on its own), so this uses Chrome's DevTools Fetch interception instead,
    which pauses before *each* request, including every redirect hop. A request for the tab's
    own page that isn't an ArcGIS address is failed before anything is sent. Content embedded
    in a story (images, videos, iframes) still loads, inside the browser sandbox."""
    cdp = await page.context.new_cdp_session(page)
    main_frame = (await cdp.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]

    async def on_paused(ev):
        try:
            url = ev["request"]["url"]
            if ev.get("frameId") == main_frame and not is_arcgis(url):
                if ev.get("redirectedRequestId") or ev.get("networkId"):
                    log(f"  blocked the page from going to {url.split('?')[0]}")
                await cdp.send("Fetch.failRequest", {"requestId": ev["requestId"], "errorReason": "BlockedByClient"})
            else:
                await cdp.send("Fetch.continueRequest", {"requestId": ev["requestId"]})
        except Exception:
            pass  # the page or request went away

    cdp.on("Fetch.requestPaused", lambda ev: asyncio.ensure_future(on_paused(ev)))
    await cdp.send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]})


def log(*a):
    print(*a, flush=True)


def now_utc() -> dt.datetime:
    return dt.datetime.now(UTC)


def parse_time(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def load_config() -> dict:
    with open(CONFIG_PATH) as f:
        return yaml.safe_load(f)


def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text() or "{}")
    return {}


def save_state(state: dict):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_name(STATE_PATH.name + ".tmp")  # write then swap, so a reader never sees half a file
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, STATE_PATH)


# --------------------------------------------------------------------------- Canvas


class Canvas:
    def __init__(self, base_url: str, token: str):
        from urllib.parse import urlsplit

        u = urlsplit(base_url.strip())
        local = u.hostname in ("localhost", "127.0.0.1")  # only for testing against a fake Canvas
        if u.scheme != "https" and not (local and u.scheme == "http"):
            raise SystemExit(f"The Canvas address must start with https:// (got '{base_url}').")
        if not u.hostname:
            raise SystemExit(f"'{base_url}' isn't a valid Canvas address.")
        self.origin = f"{u.scheme}://{u.netloc}".lower()
        self.base = self.origin + "/api/v1"
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def _get(self, url: str, params=None):
        if not url.lower().startswith(self.origin + "/"):
            raise SystemExit(f"Refusing to send the Canvas token to {url.split('?')[0]}: it isn't {self.origin}.")
        r = self.s.get(url, params=params, timeout=60, allow_redirects=False)
        if r.is_redirect:
            raise SystemExit(f"Canvas redirected to {r.headers.get('Location', '?').split('?')[0]}; stopped so the token isn't sent elsewhere.")
        r.raise_for_status()
        return r

    def get_all(self, path: str, params: dict | None = None) -> list:
        url, out = self.base + path, []
        params = dict(params or {}, per_page=100)
        while url:
            r = self._get(url, params)
            data = r.json()
            out.extend(data if isinstance(data, list) else [data])
            url, params = r.links.get("next", {}).get("url"), None
        return out

    def get(self, path: str) -> dict:
        return self._get(self.base + path).json()


def section_label(section_names: list[str], cfg: dict) -> str:
    naming = cfg.get("naming", {})
    ignore = [s.lower() for s in naming.get("ignore_sections", [])]
    names = [n for n in section_names if n.lower() not in ignore]
    rx = re.compile(naming.get("section_regex") or r"(?i)\bsec(?:tion)?\.?\s*([A-Za-z]?\d+[A-Za-z]?)")
    for n in names:  # prefer a section whose name has a section number in it
        m = rx.search(n)
        if m:
            return m.group(1) if m.groups() else m.group(0)
    return names[0] if names else "NoSection"


def clean_filename(s: str) -> str:
    s = BAD_FILENAME_CHARS.sub("", s.replace(",", " ")).strip().strip(".")
    return re.sub(r"\s+", "-", s)[:120] or "unnamed"


def extract_link(sub: dict) -> str | None:
    """Find the StoryMap link in a submission (website URL, text entry, or comment-free body)."""
    for field in ("url", "body"):
        text = sub.get(field) or ""
        if field == "body":  # HTML from a text entry: look at link targets and the visible text
            hrefs = re.findall(r'href=["\']([^"\']+)', text)
            text = " ".join(hrefs) + " " + re.sub(r"<[^>]+>", " ", text)
        m = STORY_RE.search(text) or ANY_URL_RE.search(text)
        if m:
            return m.group(0).rstrip(").,;'\"")
    return None


ASSIGNMENT_URL_RE = re.compile(r"/courses/(\d+)/assignments/(\d+)")


def assignment_list(cfg: dict) -> list[dict]:
    """Every assignment to watch, as {course_id, assignment_id, folder}.

    config.yml can list Canvas assignment links (easiest: paste them from the browser),
    optionally with a folder name, e.g.  - {url: https://..., folder: "Smith GENED 1234"}.
    The older form (canvas.course_id + numeric ids) still works.
    """
    out = []
    legacy_course = (cfg.get("canvas") or {}).get("course_id")
    entries = list(cfg.get("assignments") or []) + list((cfg.get("canvas") or {}).get("assignments") or [])
    for e in entries:
        folder = None
        if isinstance(e, dict):
            folder, e = e.get("folder"), e.get("url") or e.get("id")
        m = ASSIGNMENT_URL_RE.search(str(e))
        if m:
            out.append({"course_id": m.group(1), "assignment_id": m.group(2), "folder": folder})
        elif str(e).strip().isdigit() and legacy_course:
            out.append({"course_id": str(legacy_course), "assignment_id": str(e).strip(), "folder": folder})
        else:
            raise SystemExit(f"config.yml: can't read assignment '{e}'. Paste the assignment's Canvas link, "
                             "e.g. https://canvas.harvard.edu/courses/123456/assignments/7890123")
    unique = {}
    for a in out:  # the same assignment listed twice is watched once
        unique.setdefault((a["course_id"], a["assignment_id"]), a)
    return list(unique.values())


def gather_students(cfg: dict, canvas: Canvas, course, assignment_id) -> tuple[dict, list[dict]]:
    assignment = canvas.get(f"/courses/{course}/assignments/{assignment_id}")
    sections = canvas.get_all(f"/courses/{course}/sections", {"include[]": "students"})
    user_sections: dict[int, list[str]] = {}
    # smallest sections first, so a discussion/lab section wins over a course-wide one
    for sec in sorted(sections, key=lambda x: len(x.get("students") or [])):
        for st in sec.get("students") or []:
            user_sections.setdefault(st["id"], []).append(sec["name"])
    subs = canvas.get_all(
        f"/courses/{course}/assignments/{assignment_id}/submissions", {"include[]": "user"}
    )
    students = []
    for sub in subs:
        user = sub.get("user") or {}
        if not user or user.get("name") == "Test Student":
            continue
        due = parse_time(sub.get("cached_due_date")) or parse_time(assignment.get("due_at"))
        students.append(
            {
                "user_id": str(sub["user_id"]),
                "name": user.get("name", f"user{sub['user_id']}"),
                "sortable_name": user.get("sortable_name", ""),
                "section": section_label(user_sections.get(sub["user_id"], []), cfg),
                "url": extract_link(sub),
                "submitted_at": sub.get("submitted_at"),
                "due": due,
                "late": bool(sub.get("late")),
            }
        )
    return assignment, students


# --------------------------------------------------------------------------- ArcGIS session


SESSION_LOADER = None  # the desktop app sets this to read its encrypted copy


def session_state_from_env_or_file() -> dict | None:
    if SESSION_LOADER:
        return SESSION_LOADER()
    blob = os.environ.get("ARCGIS_SESSION", "").strip()
    if blob:
        try:
            return json.loads(gzip.decompress(base64.b64decode(blob)))
        except Exception:
            return json.loads(blob)
    if SESSION_FILE.exists():
        return json.loads(SESSION_FILE.read_text())
    return None


async def is_signed_in(context) -> bool:
    page = await context.new_page()
    try:
        await page.goto("https://www.arcgis.com/home/content.html", wait_until="load", timeout=60000)
        await page.wait_for_timeout(6000)
        return "signin" not in page.url and "oauth2/authorize" not in page.url
    finally:
        await page.close()


# --------------------------------------------------------------------------- capture


def story_print_url(url: str) -> str | None:
    m = re.match(r"https?://storymaps\.arcgis\.com/stories/([0-9a-f]{32})", url, re.I)
    return f"https://storymaps.arcgis.com/stories/{m.group(1)}/print" if m else None


NO_ACCESS_TEXT = re.compile(
    r"(don.t have (permission|access)|not authorized|sign in to (view|access)|"
    r"story (isn.t|is not) available|item does not exist|page not found|has been deleted)",
    re.I,
)


async def dismiss_signin_popups(page) -> int:
    """Close ArcGIS "Please sign in" dialogs raised by embedded maps the bot can't see."""
    closed = 0
    for _ in range(5):
        prompt = page.get_by_text(re.compile(r"Please sign in to ArcGIS", re.I))
        if not await prompt.count() or not await prompt.first.is_visible():
            break
        btn = page.get_by_role("button", name=re.compile(r"^\s*Cancel\s*$", re.I))
        if not await btn.count():
            break
        try:
            await btn.last.click(timeout=3000)
            closed += 1
        except Exception:
            break
        await page.wait_for_timeout(800)
    return closed


async def capture(context, url: str, pdf_path: Path, stamp: str, cfg: dict) -> dict:
    """Render one link to PDF. Returns {status, story_modified, final_url, note}."""
    result = {"status": "error", "story_modified": "", "final_url": "", "note": ""}
    if not is_arcgis(url):
        result.update(status="not_arcgis", note="Not an ArcGIS link, so it wasn't opened. Check it by hand.")
        return result
    page = await context.new_page()
    await guard_page(page)
    try:
        # Resolve short links (arcg.is) and redirects first.
        try:
            await page.goto(url, wait_until="load", timeout=90000)
        except Exception as e:
            if "ERR_BLOCKED_BY_CLIENT" in str(e):
                result.update(status="not_arcgis", note="The link redirects away from ArcGIS, so it wasn't opened.")
                return result
            raise
        await page.wait_for_timeout(2500)
        final = page.url
        if not is_arcgis(final):
            result.update(status="not_arcgis", final_url=final, note="The link ended up outside ArcGIS, so it wasn't captured.")
            return result
        print_url = story_print_url(final)
        resp = None
        if print_url:
            resp = await page.goto(print_url, wait_until="load", timeout=90000)
        await page.wait_for_timeout(4000)
        next_page = await page.evaluate(
            "(() => { try { return JSON.parse(document.getElementById('__NEXT_DATA__').textContent).page } catch(e) { return null } })()"
        )
        if print_url and ((resp and resp.status in (401, 403, 404)) or next_page == "/_error"):
            result.update(final_url=page.url, status="no_access",
                          note="StoryMaps says the story does not exist or is not shared with the bot's account")
            return result
        result["final_url"] = page.url

        if "signin" in page.url or "oauth2/authorize" in page.url:
            result.update(status="no_access", note="ArcGIS asked for a sign-in: story is not shared with the bot's account")
            return result
        modified = await page.evaluate(
            "(() => { try { const d = JSON.parse(document.getElementById('__NEXT_DATA__').textContent);"
            " return d.props && d.props.itemDetails ? d.props.itemDetails.modified : null } catch(e) { return null } })()"
        )
        if modified:
            result["story_modified"] = dt.datetime.fromtimestamp(modified / 1000, UTC).isoformat(timespec="minutes")
        body_text = (await page.evaluate("document.body ? document.body.innerText.slice(0, 3000) : ''")) or ""
        if print_url and not modified and NO_ACCESS_TEXT.search(body_text):
            result.update(status="no_access", note=NO_ACCESS_TEXT.search(body_text).group(0))
            return result

        # Scroll to the bottom so lazy-loaded images and maps render, then back to top.
        popups = await dismiss_signin_popups(page)
        for i in range(int(cfg.get("snapshot", {}).get("max_scroll_steps", 150))):
            at_end = await page.evaluate(
                "(() => { window.scrollBy(0, 700);"
                " return window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 5 })()"
            )
            await page.wait_for_timeout(350)
            if i % 5 == 0:
                popups += await dismiss_signin_popups(page)
            if at_end:
                break
        await page.wait_for_timeout(2500)
        await page.evaluate("window.scrollTo(0, 0)")
        await page.wait_for_timeout(1500)
        popups += await dismiss_signin_popups(page)
        if popups:
            result["note"] = "some embedded maps/layers needed an ArcGIS sign-in and may appear blank"

        header = (
            '<div style="font-size:7px;width:100%;padding:0 0.3in;color:#666;font-family:sans-serif;">'
            f"Captured {stamp} &middot; {html_escape(url)}</div>"
        )
        footer = (
            '<div style="font-size:7px;width:100%;text-align:center;color:#666;font-family:sans-serif;">'
            '<span class="pageNumber"></span> / <span class="totalPages"></span></div>'
        )
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            await page.pdf(
                path=str(pdf_path), format="Letter", print_background=True,
                display_header_footer=True, header_template=header, footer_template=footer,
                margin={"top": "0.45in", "bottom": "0.45in", "left": "0.3in", "right": "0.3in"},
            )
            result["status"] = "captured"
        except Exception as e:  # some immersive layouts refuse to print: fall back to a screenshot PDF
            await screenshot_pdf(page, pdf_path)
            result.update(status="captured", note=f"saved as screenshot PDF ({type(e).__name__})")
        if not print_url:
            result["note"] = (result["note"] + "; " if result["note"] else "") + "not a StoryMap story link: captured the page as-is"
        return result
    except Exception as e:
        result["note"] = f"{type(e).__name__}: {str(e).splitlines()[0][:200]}"
        return result
    finally:
        await page.close()


async def screenshot_pdf(page, pdf_path: Path):
    from PIL import Image

    png = await page.screenshot(full_page=True)
    img = Image.open(io.BytesIO(png)).convert("RGB")
    # split very tall screenshots into Letter-ish pages
    w, h = img.size
    page_h = int(w * 11 / 8.5)
    parts = [img.crop((0, y, w, min(y + page_h, h))) for y in range(0, h, page_h)]
    parts[0].save(pdf_path, save_all=True, append_images=parts[1:])


def html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


async def launch_sandboxed(p, headless: bool, channel: str | None):
    """Chrome's own sandbox on (Playwright turns it off by default)."""
    try:
        return await p.chromium.launch(headless=headless, channel=channel, chromium_sandbox=True)
    except Exception as e:
        # GitHub's Linux runners block the sandbox's namespaces. Only there, run without it;
        # pages opened are limited to ArcGIS (see is_arcgis), so the exposure is small.
        if os.environ.get("GITHUB_ACTIONS") == "true":
            log(f"::warning::Chrome sandbox unavailable on this runner ({type(e).__name__}); continuing without it.")
            return await p.chromium.launch(headless=headless, channel=channel, chromium_sandbox=False)
        raise


async def new_browser(p, cfg):
    channel = os.environ.get("BROWSER_CHANNEL") or cfg.get("snapshot", {}).get("browser_channel") or None
    browser = await launch_sandboxed(p, headless=True, channel=channel)
    state = session_state_from_env_or_file()
    context = await browser.new_context(
        viewport={"width": 1280, "height": 900}, storage_state=state, locale="en-US", timezone_id="UTC"
    )
    return browser, context, state is not None


# --------------------------------------------------------------------------- SharePoint (Microsoft Graph)


class SharePoint:
    CHUNK = 320 * 1024 * 10  # 3.2 MB, a multiple of 320 KiB as Graph requires

    def __init__(self, cfg: dict):
        sp = cfg["sharepoint"]
        tok = requests.post(
            f"https://login.microsoftonline.com/{os.environ['MS_TENANT_ID']}/oauth2/v2.0/token",
            data={
                "client_id": os.environ["MS_CLIENT_ID"],
                "client_secret": os.environ["MS_CLIENT_SECRET"],
                "scope": "https://graph.microsoft.com/.default",
                "grant_type": "client_credentials",
            },
            timeout=60,
        )
        tok.raise_for_status()
        self.s = requests.Session()
        self.s.headers["Authorization"] = "Bearer " + tok.json()["access_token"]
        g = "https://graph.microsoft.com/v1.0"
        site_url = re.sub(r"^https?://", "", sp["site"]).rstrip("/")
        host, _, path = site_url.partition("/")
        site = self._json(self.s.get(f"{g}/sites/{host}:/{path}"))
        drives = self._json(self.s.get(f"{g}/sites/{site['id']}/drives"))["value"]
        want = sp.get("library", "Documents")
        drive = next((d for d in drives if d["name"] == want), None) or next(
            (d for d in drives if want in ("Documents", "Shared Documents") and d["name"] in ("Documents", "Shared Documents")
             or d.get("webUrl", "").rstrip("/").endswith("/" + want.replace(" ", "%20"))), None)
        if not drive:
            raise SystemExit(f"SharePoint library '{want}' not found. Libraries on this site: {[d['name'] for d in drives]}")
        self.drive = f"{g}/drives/{drive['id']}"
        self.root_folder = sp.get("folder", "StoryMap snapshots").strip("/")

    @staticmethod
    def _json(r):
        if not r.ok:
            raise SystemExit(f"SharePoint error {r.status_code}: {r.text[:500]}")
        return r.json()

    def upload(self, local: Path, remote_rel: str):
        remote = requests.utils.quote(f"{self.root_folder}/{remote_rel}")
        data = local.read_bytes()
        if len(data) < 4 * 1024 * 1024:
            self._json(self.s.put(f"{self.drive}/root:/{remote}:/content", data=data))
            return
        sess = self._json(self.s.post(
            f"{self.drive}/root:/{remote}:/createUploadSession",
            json={"item": {"@microsoft.graph.conflictBehavior": "replace"}},
        ))
        up, total = sess["uploadUrl"], len(data)
        for start in range(0, total, self.CHUNK):
            chunk = data[start : start + self.CHUNK]
            r = requests.put(up, data=chunk, headers={
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {start}-{start + len(chunk) - 1}/{total}",
            }, timeout=300)
            if r.status_code not in (200, 201, 202):
                raise SystemExit(f"SharePoint upload failed {r.status_code}: {r.text[:300]}")


def sharepoint_wanted(cfg: dict) -> bool:
    sp = cfg.get("sharepoint") or {}
    have = all(os.environ.get(k) for k in ("MS_TENANT_ID", "MS_CLIENT_ID", "MS_CLIENT_SECRET"))
    if sp.get("enabled") is True and not have:
        raise SystemExit("sharepoint.enabled is true but MS_TENANT_ID / MS_CLIENT_ID / MS_CLIENT_SECRET are not set")
    return bool(sp.get("enabled", "auto") and have and sp.get("site"))


# --------------------------------------------------------------------------- run


MANIFEST_FIELDS = [
    "name", "section", "file", "status", "edited_after_deadline", "changed_since_snapshot",
    "updated_file", "link", "submitted_at", "deadline", "captured_at", "story_last_modified",
    "latest_modified", "changes_checked_at", "late_submission", "note",
]


def safe_folder(name: str) -> str:
    return BAD_FILENAME_CHARS.sub("", str(name)).strip().strip(".")[:100] or "folder"


def folder_name(assignment: dict) -> str:
    return assignment.get("_folder") or safe_folder(assignment["name"])


def plan_jobs(cfg: dict, args) -> tuple[list, dict, dict]:
    """Work out which students are due for a snapshot right now. No browser needed."""
    token = os.environ.get("CANVAS_TOKEN")
    if not token:
        raise SystemExit("CANVAS_TOKEN is not set (Canvas > Account > Settings > New access token)")
    canvas = Canvas(cfg["canvas"]["base_url"], token)
    snap = cfg.get("snapshot", {})
    delay = dt.timedelta(minutes=int(snap.get("delay_minutes", 60)))
    window = dt.timedelta(days=int(snap.get("watch_days", 14)))
    state = load_state()
    t_now = now_utc()
    only = set()
    for a in getattr(args, "assignment", None) or []:
        m = ASSIGNMENT_URL_RE.search(str(a))
        only.add(m.group(2) if m else str(a).strip())
    force = getattr(args, "force", False)
    # "Save unsaved now": everyone not yet saved, whatever the time. Students whose deadline
    # hasn't come yet get a draft PDF in a Drafts subfolder, and are still saved at their deadline.
    unsaved = getattr(args, "unsaved", False)

    jobs = []  # (assignment_id, assignment, student, pdf path relative to the assignment folder, "final" | "draft")
    per_assignment = {}
    course_names: dict[str, str] = {}
    for item in assignment_list(cfg):
        course, raw_aid = item["course_id"], item["assignment_id"]
        aid = f"{course}-{raw_aid}"  # state key
        if only and raw_aid not in only and aid not in only:
            continue
        if course not in course_names:
            c = canvas.get(f"/courses/{course}")
            course_names[course] = c.get("course_code") or c.get("name") or f"Course {course}"
        assignment, students = gather_students(cfg, canvas, course, raw_aid)
        course_folder = item["folder"] or course_names[course]
        assignment["_folder"] = f"{safe_folder(course_folder)}/{safe_folder(assignment['name'])}"
        per_assignment[aid] = (assignment, students)
        a_state = state.setdefault(aid, {})
        used_names = {v.get("file") for v in a_state.values()}
        log(f"\n== {assignment['name']} (id {aid}): {len(students)} students")
        skipped = {"waiting": 0, "old": 0, "nodue": 0, "nolink": 0, "notarcgis": 0, "done": 0}
        for st in students:
            prev = a_state.get(st["user_id"], {})
            due = st["due"]
            draft = unsaved and due is not None and t_now < due
            if due is None and not (force or unsaved):
                skipped["nodue"] += 1
                continue
            ready_at = (due or t_now) + delay
            if not (force or unsaved) and t_now < ready_at:
                skipped["waiting"] += 1
                continue
            if not (force or unsaved) and t_now > ready_at + window:
                skipped["old"] += 1
                continue
            if not st["url"]:
                skipped["nolink"] += 1
                if prev.get("status") not in ("captured", "draft_saved") and not draft:
                    a_state[st["user_id"]] = {**prev, "status": "no_link"}
                continue
            if not is_arcgis(st["url"]):
                skipped["notarcgis"] += 1
                if prev.get("status") != "captured" and not draft:
                    a_state[st["user_id"]] = {**prev, "status": "not_arcgis", "url": st["url"],
                                              "note": "Not an ArcGIS link, so it wasn't opened. Check it by hand."}
                continue
            already = prev.get("status") == "captured"
            if already and prev.get("url") == st["url"]:
                skipped["done"] += 1
                continue  # done; keep the deadline copy, never overwrite it
            if (not already and not unsaved and prev.get("url") == st["url"]
                    and prev.get("attempts", 0) >= int(snap.get("max_attempts", 24))):
                continue
            base = clean_filename(cfg.get("naming", {}).get("filename", "{name}_{section}").format(
                name=st["name"], section=st["section"], last_first=st["sortable_name"], user_id=st["user_id"]))
            if draft:
                if already:  # has a real copy already (and resubmitted early): keep that; the new link is saved at the deadline
                    continue
                dbase = f"Drafts/{base}_draft-{dt.datetime.now().strftime('%Y%m%d-%H%M')}"
                name, n = dbase, 2
                while f"{name}.pdf" in used_names:  # two students with the same name, same minute
                    name, n = f"{dbase}_{n}", n + 1
                used_names.add(f"{name}.pdf")
                jobs.append((aid, assignment, st, f"{name}.pdf", "draft"))
                continue
            if already:  # resubmitted a different link after we captured: keep both
                base += "_resubmitted-" + t_now.strftime("%Y%m%d-%H%M")
            name, n = base, 2
            while f"{name}.pdf" in used_names and prev.get("file") != f"{name}.pdf":
                name, n = f"{base}_{n}", n + 1
            used_names.add(f"{name}.pdf")
            jobs.append((aid, assignment, st, f"{name}.pdf", "final"))
        why = {"waiting": "deadline (+ delay) not reached yet", "old": f"deadline more than {window.days} days ago, so skipped",
               "nodue": "no due date in Canvas", "nolink": "no link submitted",
               "notarcgis": "submitted a non-ArcGIS link (not opened; check by hand)", "done": "already saved"}
        notes = [f"{n} {why[k]}" for k, n in skipped.items() if n]
        if notes:
            log("  " + "; ".join(notes))
        if skipped["old"]:
            log("  (To save old submissions anyway, use 'Save unsaved now'. The PDF will show today's version.)")
    return jobs, per_assignment, state


def due_check(args):
    """For GitHub Actions: say whether this hour has anything to capture, so idle runs stay short."""
    jobs, _, _ = plan_jobs(load_config(), args)
    log(f"{len(jobs)} link(s) due")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"work={'true' if jobs else 'false'}\n")


async def run(args):
    cfg = load_config()
    snap = cfg.get("snapshot", {})
    delay = dt.timedelta(minutes=int(snap.get("delay_minutes", 60)))
    parallel = max(1, int(snap.get("parallel", 3)))
    t_now = now_utc()
    jobs, per_assignment, state = plan_jobs(cfg, args)

    drafts = sum(1 for j in jobs if j[4] == "draft")
    log(f"\n{len(jobs)} link(s) to capture now" + (f", {drafts} of them as drafts (deadline not reached)" if drafts else ""))
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser, context, has_session = await new_browser(p, cfg)
        if jobs and has_session and not await is_signed_in(context):
            log("::warning::The saved ArcGIS session has expired; org-only stories will be marked no_access. Run `python snapshot.py login` again.")
        sem = asyncio.Semaphore(parallel)

        async def do(job):
            aid, assignment, st, fname, kind = job
            async with sem:
                stamp_dt = now_utc()
                stamp = stamp_dt.strftime("%Y-%m-%d %H:%M UTC")
                path = OUTPUT / folder_name(assignment) / fname
                res = await capture(context, st["url"], path, stamp, cfg)
                prev = state[aid].get(st["user_id"], {})
                if kind == "draft":  # never counts as the deadline copy
                    if res["status"] == "captured":
                        state[aid][st["user_id"]] = {
                            **prev, "status": "draft_saved", "url": st["url"], "draft_file": fname,
                            "drafted_at": stamp_dt.isoformat(timespec="minutes"),
                            "note": f"Draft only, saved before the deadline: {fname}"}
                    log(f"  {'✓' if res['status']=='captured' else '✗'} {st['name']} [{st['section']}] "
                        f"draft {res['status']} {res['note']}")
                    return
                if res["status"] == "captured":
                    entry = {"status": "captured", "url": st["url"], "file": fname,
                             "captured_at": stamp_dt.isoformat(timespec="minutes"),
                             "story_modified": res["story_modified"], "note": res["note"]}
                    if prev.get("status") == "captured":  # resubmission: keep the original record too
                        entry["earlier"] = prev.get("earlier", []) + [{k: prev[k] for k in ("url", "file", "captured_at", "story_modified") if k in prev}]
                    state[aid][st["user_id"]] = entry
                else:
                    if prev.get("status") == "captured":
                        log(f"  ! {st['name']}: resubmitted link failed: {res['note']}")
                        return
                    state[aid][st["user_id"]] = {"status": res["status"], "url": st["url"], "note": res["note"],
                                                 "attempts": prev.get("attempts", 0) + 1,
                                                 "last_try": stamp_dt.isoformat(timespec="minutes")}
                log(f"  {'✓' if res['status']=='captured' else '✗'} {st['name']} [{st['section']}] {res['status']} {res['note']}")

        await asyncio.gather(*(do(j) for j in jobs))
        await browser.close()
    save_state(state)

    # manifests (rebuilt every run so they always show who is still missing)
    for aid, (assignment, students) in per_assignment.items():
        write_manifest(assignment, students, state.get(aid, {}), delay, t_now)

    new_by_key = {}
    for aid, _, st, fname, kind in jobs:
        e = state[aid].get(st["user_id"], {})
        if e.get("file" if kind == "final" else "draft_file") == fname and e.get("status") in ("captured", "draft_saved"):
            new_by_key.setdefault(aid, []).append(fname)
    publish(cfg, per_assignment, new_by_key, args)


def publish(cfg: dict, per_assignment: dict, new_by_key: dict, args):
    """Copy new PDFs + manifests to --out and/or SharePoint (manifests always, when something is new)."""
    copy_out = Path(os.path.expanduser(args.out)) if getattr(args, "out", None) else None
    force_manifest = getattr(args, "upload_manifest", False)
    if not copy_out and not sharepoint_wanted(cfg):
        return
    sp = SharePoint(cfg) if sharepoint_wanted(cfg) and (any(new_by_key.values()) or force_manifest) else None
    for aid, (assignment, _) in per_assignment.items():
        folder = folder_name(assignment)
        new_files = new_by_key.get(aid, [])
        if not new_files and not force_manifest:
            continue
        for rel in new_files + ["_manifest.csv"]:  # rel may include a subfolder (Drafts/...)
            f = OUTPUT / folder / rel
            if not f.exists():
                continue
            if copy_out:
                dest = copy_out / folder / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if rel == "_manifest.csv" or not dest.exists():
                    shutil.copy2(f, dest)
            if sp:
                sp.upload(f, f"{folder}/{rel}")
        where = " and ".join(x for x in [f"'{copy_out}'" if copy_out else "", "SharePoint" if sp else ""] if x)
        if where:
            log(f"Copied {len(new_files)} PDF(s) + manifest for '{assignment['name']}' to {where}")


def write_manifest(assignment, students, a_state, delay, t_now):
    folder = OUTPUT / folder_name(assignment)
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for st in sorted(students, key=lambda s: (s["section"], s["sortable_name"])):
        e = a_state.get(st["user_id"], {})
        due = st["due"]
        status = e.get("status") or ("waiting_for_deadline" if due and t_now < due + delay else "not_checked")
        edited_after = ""
        newest = max((parse_time(x) for x in (e.get("story_modified"), e.get("latest_modified")) if x), default=None)
        if newest and due:
            edited_after = "YES" if newest > due else "no"
        updates = e.get("updates") or []
        changed = ("YES" if updates else "no") if e.get("changes_checked_at") else ""
        rows.append({
            "name": st["name"], "section": st["section"], "file": e.get("file", ""), "status": status,
            "link": st["url"] or "", "submitted_at": st["submitted_at"] or "",
            "deadline": due.isoformat(timespec="minutes") if due else "",
            "captured_at": e.get("captured_at", ""), "story_last_modified": e.get("story_modified", ""),
            "edited_after_deadline": edited_after, "late_submission": "YES" if st["late"] else "",
            "changed_since_snapshot": changed, "updated_file": updates[-1]["file"] if updates else "",
            "latest_modified": e.get("latest_modified", ""), "changes_checked_at": e.get("changes_checked_at", ""),
            "note": e.get("note", ""),
        })
    with open(folder / "_manifest.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=MANIFEST_FIELDS)
        w.writeheader()
        w.writerows(rows)


async def read_modified(context, url: str) -> tuple[str, str | None]:
    """Open a story just far enough to read when it was last published. Returns (status, iso time)."""
    if not is_arcgis(url):
        return "not_arcgis", None
    page = await context.new_page()
    await guard_page(page)
    try:
        try:
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=90000)
        except Exception as e:
            if "ERR_BLOCKED_BY_CLIENT" in str(e):
                return "not_arcgis", None
            raise
        await page.wait_for_timeout(1500)
        if not is_arcgis(page.url):
            return "not_arcgis", None
        if "signin" in page.url or "oauth2/authorize" in page.url or (resp and resp.status in (401, 403, 404)):
            return "no_access", None
        modified = await page.evaluate(
            "(() => { try { const d = JSON.parse(document.getElementById('__NEXT_DATA__').textContent);"
            " return d.props && d.props.itemDetails ? d.props.itemDetails.modified : null } catch(e) { return null } })()"
        )
        if not modified:
            return "unknown", None
        return "ok", dt.datetime.fromtimestamp(modified / 1000, UTC).isoformat(timespec="minutes")
    except Exception as e:
        return f"error: {type(e).__name__}", None
    finally:
        await page.close()


async def check_changes(args):
    """For every story already saved, see whether the student has republished it since.
    If so, save the new version as an extra PDF (the deadline PDF is kept) and flag it."""
    cfg = load_config()
    token = os.environ.get("CANVAS_TOKEN")
    if not token:
        raise SystemExit("CANVAS_TOKEN is not set")
    canvas = Canvas(cfg["canvas"]["base_url"], token)
    snap = cfg.get("snapshot", {})
    delay = dt.timedelta(minutes=int(snap.get("delay_minutes", 60)))
    state = load_state()
    t_now = now_utc()
    per_assignment, targets = {}, []
    course_names: dict[str, str] = {}
    for item in assignment_list(cfg):
        course, raw_aid = item["course_id"], item["assignment_id"]
        aid = f"{course}-{raw_aid}"
        entries = state.get(aid, {})
        if not any(e.get("status") == "captured" for e in entries.values()):
            continue
        if course not in course_names:
            c = canvas.get(f"/courses/{course}")
            course_names[course] = c.get("course_code") or c.get("name") or f"Course {course}"
        assignment, students = gather_students(cfg, canvas, course, raw_aid)
        assignment["_folder"] = f"{safe_folder(item['folder'] or course_names[course])}/{safe_folder(assignment['name'])}"
        per_assignment[aid] = (assignment, students)
        by_id = {st["user_id"]: st for st in students}
        for uid, e in entries.items():
            if e.get("status") == "captured" and uid in by_id:
                targets.append((aid, assignment, by_id[uid], e))
    log(f"Checking {len(targets)} saved stor{'y' if len(targets) == 1 else 'ies'} for changes")

    from playwright.async_api import async_playwright

    new_by_key: dict[str, list[str]] = {}
    changed_names = []
    async with async_playwright() as p:
        browser, context, _ = await new_browser(p, cfg)
        sem = asyncio.Semaphore(max(1, int(snap.get("parallel", 3))))

        async def do(t):
            aid, assignment, st, e = t
            async with sem:
                status, modified = await read_modified(context, e["url"])
                e["changes_checked_at"] = t_now.isoformat(timespec="minutes")
                if status != "ok":
                    log(f"  ? {st['name']}: couldn't read the live story ({status})")
                    return
                e["latest_modified"] = modified
                baseline = e.get("updates", [{}])[-1].get("modified") if e.get("updates") else e.get("story_modified")
                baseline_t = parse_time(baseline) if baseline else (st["due"] or None)
                if baseline_t and parse_time(modified) <= baseline_t:
                    return
                base = os.path.splitext(e["file"])[0]
                fname = f"{base}_updated-{t_now.strftime('%Y%m%d-%H%M')}.pdf"
                stamp = t_now.strftime("%Y-%m-%d %H:%M UTC")
                res = await capture(context, e["url"], OUTPUT / folder_name(assignment) / fname, stamp, cfg)
                if res["status"] == "captured":
                    e.setdefault("updates", []).append({"modified": res["story_modified"] or modified, "file": fname,
                                                        "captured_at": t_now.isoformat(timespec="minutes")})
                    e["latest_modified"] = res["story_modified"] or modified
                    new_by_key.setdefault(aid, []).append(fname)
                    changed_names.append(st["name"])
                    log(f"  ! {st['name']} [{st['section']}] changed (republished {modified}); saved {fname}")
                else:
                    log(f"  ! {st['name']} changed but the new version couldn't be saved: {res['note']}")

        await asyncio.gather(*(do(t) for t in targets))
        await browser.close()
    save_state(state)
    for aid, (assignment, students) in per_assignment.items():
        write_manifest(assignment, students, state.get(aid, {}), delay, t_now)
    publish(cfg, per_assignment, new_by_key, args)
    log(f"{len(changed_names)} changed since their snapshot" + (": " + ", ".join(changed_names) if changed_names else ""))
    return changed_names


async def test_url(args):
    cfg = load_config()
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser, context, has_session = await new_browser(p, cfg)
        if has_session:
            log("ArcGIS session:", "signed in" if await is_signed_in(context) else "EXPIRED (run login again)")
        out = OUTPUT / "test" / "test_capture.pdf"
        res = await capture(context, args.url, out, now_utc().strftime("%Y-%m-%d %H:%M UTC"), cfg)
        await browser.close()
    log(json.dumps(res, indent=2))
    if res["status"] == "captured":
        log(f"PDF: {out}")
    else:
        sys.exit(1)


async def interactive_login(portal: str | None = None, channel: str | None = None, timeout_min: int = 10) -> dict | None:
    """Open a visible browser, wait (up to timeout_min) until the person has signed in to ArcGIS,
    and return the session (cookies) to reuse later. Returns None if they never finished."""
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await launch_sandboxed(p, headless=False, channel=channel or os.environ.get("BROWSER_CHANNEL") or None)
        context = await browser.new_context(viewport={"width": 1200, "height": 850})
        page = await context.new_page()
        await page.goto(portal or "https://www.arcgis.com/home/signin.html")
        ok = False
        for _ in range(timeout_min * 20):  # check every 3 s
            await asyncio.sleep(3)
            if page.is_closed():
                break
            u = page.url
            if re.match(r"https://[\w.-]*arcgis\.com/home/", u) and "signin" not in u:
                ok = await is_signed_in(context)
                if ok:
                    break
        if ok:
            # Visit StoryMaps once so its own sign-in is stored too.
            await page.goto("https://storymaps.arcgis.com/stories", wait_until="load")
            await page.wait_for_timeout(5000)
            state = await context.storage_state()
        await browser.close()
    if not ok:
        return None
    keep = ("arcgis.com",)
    state["cookies"] = [c for c in state["cookies"] if any(k in c["domain"] for k in keep)]
    state["origins"] = [o for o in state.get("origins", []) if any(k in o["origin"] for k in keep)]
    return state


async def login(args):
    log("\nA browser window is opening. Sign in to ArcGIS there with your school account.")
    log("It closes by itself once you're signed in (you have 10 minutes).")
    state = await interactive_login(args.portal)
    if not state:
        log("Sign-in wasn't completed. Nothing saved.")
        sys.exit(1)
    SESSION_FILE.write_text(json.dumps(state))
    blob = base64.b64encode(gzip.compress(json.dumps(state).encode())).decode()
    (ROOT / "arcgis_session.secret.txt").write_text(blob)
    log("\nSaved. For GitHub, put the contents of arcgis_session.secret.txt into a repository secret named ARCGIS_SESSION:")
    log("   gh secret set ARCGIS_SESSION < arcgis_session.secret.txt")
    log("Then delete arcgis_session.secret.txt. Treat it like a password: it signs in as you.")


async def check_login(args):
    cfg = load_config()
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser, context, has_session = await new_browser(p, cfg)
        ok = has_session and await is_signed_in(context)
        await browser.close()
    log("ArcGIS session OK" if ok else ("No ArcGIS session saved" if not has_session else "ArcGIS session EXPIRED"))
    sys.exit(0 if ok else 1)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--out", help="also copy PDFs here, e.g. a OneDrive-synced SharePoint folder")
    r.add_argument("--assignment", action="append", help="only this Canvas assignment id (repeatable)")
    r.add_argument("--force", action="store_true", help="capture now even if the deadline hasn't passed (for testing)")
    r.add_argument("--upload-manifest", action="store_true", help="re-upload the manifest even when nothing new was captured")
    t = sub.add_parser("test-url")
    t.add_argument("url")
    lg = sub.add_parser("login")
    lg.add_argument("--portal", help="your organization's sign-in URL, e.g. https://YOURORG.maps.arcgis.com/home/signin.html")
    sub.add_parser("check-login")
    sub.add_parser("due-check")
    cc = sub.add_parser("check-changes", help="re-check saved stories; save + flag any republished since")
    cc.add_argument("--out", help="also copy new PDFs here")
    args = ap.parse_args()
    if args.cmd == "due-check":
        return due_check(args)
    fn = {"run": run, "test-url": test_url, "login": login, "check-login": check_login,
          "check-changes": check_changes}[args.cmd]
    asyncio.run(fn(args))


if __name__ == "__main__":
    main()
