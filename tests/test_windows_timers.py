"""Run on GitHub's Windows runner before each build: installs the deadline timer in the real
Task Scheduler (under a test name), checks its settings, and removes it again.

    python tests/test_windows_timers.py
"""
import datetime as dt
import os
import subprocess
import sys
import tempfile

os.environ["SNAPSHOT_APP_HOME"] = tempfile.mkdtemp()  # test name for the task, test settings folder
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app  # noqa: E402

if not app.IS_WIN:
    print("Windows only; skipped.")
    sys.exit(0)

app.secret_get = lambda name: None  # keep the runner's Credential Manager out of it
app.secret_set = lambda name, value: None

due = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).isoformat()
s = {"auto_save": True, "delay_minutes": 60, "folder": "C:\\x",
     "assignments": [{"url": "https://canvas.example.edu/courses/1/assignments/2", "name": "Test", "due_at": due}]}
assert app.timers_install(s, force=True), "not installed"
assert app.timers_present(), "task not found"
r = subprocess.run(["schtasks", "/Query", "/TN", app.TASK_NAME, "/XML"], capture_output=True, text=True)
print(r.stdout)
assert r.returncode == 0, r.stderr
want_at = app.upcoming_saves(s)[0]["at"].strftime("%Y-%m-%dT%H:%M:00")
for want in (want_at, "<StartWhenAvailable>true</StartWhenAvailable>",
             "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>",
             "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>", "--auto"):
    assert want in r.stdout, f"missing {want}"
assert r.stdout.count("<TimeTrigger>") == 3, "expected the save plus two retries"
app.timers_remove()
assert not app.timers_present(), "task not removed"

# the lock check (Windows API via ctypes): this process is alive, a made-up one isn't
app.LOCK.write_text(str(os.getpid()))
assert app.lock_active(), "live lock not seen"
app.LOCK.write_text("4194300")
assert not app.lock_active(), "dead lock seen as live"
app.LOCK.unlink()

# what the settings page shows every few seconds: no Task Scheduler call, Windows date format works
calls = []
real_run = subprocess.run
subprocess.run = lambda *a, **k: (calls.append(a), real_run(*a, **k))[1]
app.save_settings(s)
st = app.page_state()
subprocess.run = real_run
assert not calls, f"page refresh ran a program: {calls}"
assert st["upcoming"] and st["upcoming"][0]["at"], st["upcoming"]
print("upcoming:", st["upcoming"])
print("OK: deadline timer installs, has the right settings, and is removed; lock and page checks pass.")
