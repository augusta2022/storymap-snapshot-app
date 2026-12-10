# URL allow-list and Canvas token-safety checks. Run: python tests/test_urls_and_canvas.py .
import sys, threading, json
from http.server import BaseHTTPRequestHandler, HTTPServer
sys.path.insert(0, sys.argv[1]); import snapshot
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m)
for u, want in [("https://storymaps.arcgis.com/stories/abc", True), ("https://arcg.is/1abc", True), ("https://harvard.maps.arcgis.com/apps/x", True),
                ("http://storymaps.arcgis.com/stories/abc", False), ("https://evil.com/?x=arcgis.com", False), ("https://arcgis.com.evil.com/", False),
                ("https://evilarcgis.com/", False), ("javascript:alert(1)", False)]:
    ok(snapshot.is_arcgis(u) == want, f"is_arcgis({u}) == {want}")
try: snapshot.Canvas("http://canvas.harvard.edu", "t"); ok(False, "http Canvas refused")
except SystemExit as e: ok(True, f"http Canvas refused: {e}")
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        seen.append((self.path, self.headers.get("Authorization")))
        if self.path.startswith("/api/v1/page"):
            self.send_response(200); self.send_header("Content-Type","application/json")
            self.send_header("Link", '<http://127.0.0.1:8799/api/v1/stolen>; rel="next"'); self.end_headers(); self.wfile.write(b"[1]")
        elif self.path.startswith("/api/v1/redir"):
            self.send_response(302); self.send_header("Location", "http://127.0.0.1:8799/x"); self.end_headers()
seen = []
srv = HTTPServer(("127.0.0.1", 8798), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
c = snapshot.Canvas("http://127.0.0.1:8798", "secret-token")
try: c.get_all("/page"); ok(False, "foreign pagination refused")
except SystemExit as e: ok("Refusing" in str(e), f"foreign pagination refused: {e}")
try: c.get("/redir"); ok(False, "redirect refused")
except SystemExit as e: ok("redirected" in str(e), f"redirect refused: {e}")
ok(all("stolen" not in p for p, _ in seen), "token never sent to the other server")
