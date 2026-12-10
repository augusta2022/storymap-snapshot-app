# Redirect guard test. Run: python tests/test_redirects.py . /tmp/out.pdf  (needs Google Chrome)
# A local "allowed" server stands in for ArcGIS; a second "outside" server records any visit.
import asyncio, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as HTTPServer
from urllib.parse import urlsplit
sys.path.insert(0, sys.argv[1]); import snapshot
GOOD, EVIL = "http://127.0.0.1:8801", "http://127.0.0.1:8802"
snapshot.is_arcgis = lambda u: urlsplit(u).netloc == "127.0.0.1:8801"   # stand-in for ArcGIS
evil_hits = []
routes = {"/bad1": ("302", EVIL + "/evil"), "/good": ("302", "/hop2"), "/hop2": ("301", GOOD + "/ok"),
          "/chain": ("302", "/hop3"), "/hop3": ("307", EVIL + "/evil2"),
          "/js": ("200", f"<script>location='{EVIL}/evil3'</script>"), "/ok": ("200", "<h1>story</h1>")}
class G(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        code, val = routes.get(self.path.split("?")[0], ("404", ""))
        self.send_response(int(code))
        if code.startswith("3"): self.send_header("Location", val); self.send_header("Content-Length","0"); self.end_headers()
        else: b_=val.encode(); self.send_header("Content-Type","text/html"); self.send_header("Content-Length",str(len(b_))); self.end_headers(); self.wfile.write(b_)
class E(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        evil_hits.append(self.path); self.send_response(200); self.end_headers(); self.wfile.write(b"evil")
for port, h in ((8801, G), (8802, E)):
    threading.Thread(target=HTTPServer(("127.0.0.1", port), h).serve_forever, daemon=True).start()
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m)
async def main():
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        b = await snapshot.launch_sandboxed(p, headless=True, channel="chrome"); ctx = await b.new_context()
        async def nav(path):
            pg = await ctx.new_page(); await snapshot.guard_page(pg)
            try: await pg.goto(GOOD + path, wait_until="load"); await pg.wait_for_timeout(1500); r = pg.url
            except Exception as e: r = "BLOCKED" if "BLOCKED_BY_CLIENT" in str(e) else f"ERR {str(e)[:80]}"
            await pg.close(); return r
        n = len(evil_hits); r = await nav("/bad1"); ok(r == "BLOCKED" and len(evil_hits) == n, f"302 straight to outside site blocked ({r}); outside server reached {len(evil_hits)-n} times")
        r = await nav("/good"); ok(r == GOOD + "/ok", f"allowed 302 -> 301 chain followed to {r}")
        n = len(evil_hits); r = await nav("/chain"); ok(r == "BLOCKED" and len(evil_hits) == n, f"outside hop in the middle of a chain blocked ({r}); outside server reached {len(evil_hits)-n} times")
        n = len(evil_hits); r = await nav("/js"); ok("8802" not in r and len(evil_hits) == n, f"script redirect blocked (stayed at {r}); outside server reached {len(evil_hits)-n} times")
        res = await snapshot.capture(ctx, GOOD + "/chain", __import__("pathlib").Path(sys.argv[2]), "now", {})
        ok(res["status"] == "not_arcgis", f"capture() of a bad chain -> {res['status']}: {res['note']}")
        st = await snapshot.read_modified(ctx, GOOD + "/bad1"); ok(st[0] == "not_arcgis", f"check-for-changes read of a bad redirect -> {st[0]}")
        await b.close()
    ok(not evil_hits, f"outside server never contacted (hits: {evil_hits})")
asyncio.run(main())
