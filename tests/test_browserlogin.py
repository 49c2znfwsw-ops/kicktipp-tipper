"""Anmeldung im Browser: echter Chromium-Durchlauf gegen eine nachgebaute Kicktipp-Anmeldung."""
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from kicktipp_tipper.sources.kicktipp import KicktippClient, KicktippLoginError

CHROMIUM = os.environ.get("KICKTIPP_TEST_CHROMIUM", "/opt/pw-browsers/chromium")


class Fake(BaseHTTPRequestHandler):
    # Das Absenden per Skript ersetzt den Menschen, der im echten Fenster die Sicherheitsabfrage löst
    LOGIN = ('<form id="loginFormular" method="post" action="/loginaction"><input type="email" name="kennung">'
             '<input type="password" name="passwort" value="x"></form>'
             '<script>setTimeout(() => document.forms[0].submit(), 300)</script>')

    def log_message(self, *a):
        pass

    def _send(self, body, headers=()):
        self.send_response(200 if not headers else 302)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        if "login=ok" in (self.headers.get("Cookie") or "") and "tippabgabe" in self.path:
            return self._send("<div id='tippabgabeSpiele'>Spiele</div>")
        if "/info/profil/login" in self.path or "tippabgabe" in self.path:
            return self._send(self.LOGIN)
        return self._send("<p>Startseite</p>")

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self._send("", [("Set-Cookie", "login=ok; Path=/"), ("Location", "/")])


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_browser_login_hands_over_session(server, tmp_path, monkeypatch):
    pytest.importorskip("playwright")
    if not Path(CHROMIUM).exists():
        pytest.skip("kein Chromium für den Test")
    from kicktipp_tipper.browserlogin import browser_login

    monkeypatch.setenv("KICKTIPP_BROWSER", CHROMIUM)
    monkeypatch.setenv("KICKTIPP_BROWSER_HEADLESS", "1")
    cookies, ua = browser_login(server, "runde", f"{server}/info/profil/login", tmp_path / "profil", user="u@x.de", timeout_s=30)
    assert {"login": "ok"}.items() <= {c["name"]: c["value"] for c in cookies}.items() and ua

    # Übergabe an den Client: Sitzung wird gespeichert und nach einem Neustart wieder benutzt
    import kicktipp_tipper.sources.kicktipp as kt

    monkeypatch.setattr(kt, "BASE", server)
    sess = tmp_path / "kicktipp-sitzung.json"
    client = KicktippClient("runde", None, None, session_file=sess)
    client.use_browser_session(cookies, ua)
    assert sess.exists() and "tippabgabeSpiele" in client._get(f"{server}/runde/tippabgabe")
    again = KicktippClient("runde", None, None, session_file=sess)
    assert again.browser_session and again.s.headers["User-Agent"] == ua
    assert "tippabgabeSpiele" in again._get(f"{server}/runde/tippabgabe")
    # Sitzung abgelaufen: kein Passwort-Versuch, sondern Hinweis auf die Browser-Anmeldung
    again.s.cookies.clear()
    with pytest.raises(KicktippLoginError, match="Im Browser anmelden"):
        again._get(f"{server}/runde/tippabgabe")
