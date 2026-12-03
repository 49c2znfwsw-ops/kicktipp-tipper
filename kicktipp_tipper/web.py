"""Web-Oberfläche und JSON-API."""
from __future__ import annotations

import secrets
from fractions import Fraction
import threading
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

import os

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import FileResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from . import __version__
from .updatecheck import newer_version
from .engine import Engine

STATIC = Path(__file__).parent / "static"


class RefreshRequest(BaseModel):
    spieltag: int | None = None


class Tip(BaseModel):
    key: str
    heim: int = Field(ge=0, le=99)
    gast: int = Field(ge=0, le=99)


class SeenRequest(BaseModel):
    keys: list[str] | None = None  # None = alle


class SettingsRequest(BaseModel):
    werte: dict[str, float] | None = None  # None = auf Standard zurücksetzen


class OddsRequest(BaseModel):
    abrufen: bool = False
    schluessel: str | None = None  # gesetzt = speichern ("" löscht)


class LoginRequest(BaseModel):
    user: str = Field(min_length=1, max_length=200)
    passwort: str = Field(min_length=1, max_length=200)


class HistoryRequest(BaseModel):
    alles: bool = False  # auch abgeschlossene Spieltage neu laden


class ReleaseRequest(BaseModel):
    spieltag: int | None = None
    tips: list[Tip]


def create_app(engine: Engine, background: bool = True) -> FastAPI:
    stop = threading.Event()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if background:
            threading.Thread(target=engine.run_forever, args=(stop,), daemon=True).start()
        yield
        stop.set()

    app = FastAPI(title="Kicktipp-Tipper", lifespan=lifespan)
    basic = HTTPBasic(auto_error=False)

    def auth(creds: HTTPBasicCredentials | None = Depends(basic)) -> None:
        pw = engine.cfg.ui_password
        if not pw:
            return
        if creds is None or not secrets.compare_digest(creds.password.encode(), pw.encode()):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, headers={"WWW-Authenticate": "Basic"})

    @app.get("/", dependencies=[Depends(auth)])
    def index():
        # nie aus dem Browser-Zwischenspeicher: sonst sieht man nach einem Update die alte Oberfläche
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/version")
    def version():
        return {"version": __version__}

    @app.post("/api/beenden")
    def beenden(request: Request):
        """Beendet dieses Programm – damit eine neu gestartete Version übernehmen kann (nur vom eigenen Rechner)."""
        if request.client is None or request.client.host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(403, "Nur vom eigenen Rechner erlaubt.")
        stop.set()
        threading.Timer(0.5, os._exit, [0]).start()
        return {"ok": True}

    @app.get("/api/state", dependencies=[Depends(auth)])
    def state():
        return {
            "state": engine.state,
            "regeln": asdict(engine.cfg.rules),
            "auto_freigabe_minuten": engine.cfg.auto_freigabe_minuten,
            "strategieverbot": (
                f"{Fraction(engine.cfg.strategieverbot.max_share).limit_denominator(12)} gleiche Ergebnisse ab {engine.cfg.strategieverbot.min_matches} Spielen"
                if engine.cfg.strategieverbot
                else None
            ),
            "aktualisieren_minuten": engine.cfg.aktualisieren_minuten,
            "version": __version__,
            "neuere_version": newer_version(),
        }

    @app.post("/api/refresh", dependencies=[Depends(auth)])
    def refresh(req: RefreshRequest):
        try:
            return engine.refresh(req.spieltag)
        except Exception as e:
            raise HTTPException(502, f"Aktualisierung fehlgeschlagen: {e}")

    @app.post("/api/release", dependencies=[Depends(auth)])
    def release(req: ReleaseRequest):
        if not req.tips:
            raise HTTPException(400, "Keine Tipps ausgewählt.")
        try:
            engine.release(req.spieltag, {t.key: (t.heim, t.gast) for t in req.tips})
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(502, f"Freigabe fehlgeschlagen: {e}")
        return engine.state

    @app.post("/api/seen", dependencies=[Depends(auth)])
    def seen(req: SeenRequest):
        return engine.mark_seen(req.keys)

    @app.get("/api/einstellungen", dependencies=[Depends(auth)])
    def einstellungen():
        return engine.settings()

    @app.post("/api/einstellungen", dependencies=[Depends(auth)])
    def einstellungen_setzen(req: SettingsRequest):
        result = engine.update_settings(req.werte)
        return {**result, "state": engine.state}

    browser = {"status": "bereit", "meldung": None}  # Anmeldung im Browser: bereit / laeuft / ok / fehler

    def local_only(request: Request) -> None:
        if request.client is None or request.client.host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(403, "Den Kicktipp-Login kann man nur am eigenen Rechner ändern.")

    @app.get("/api/login", dependencies=[Depends(auth)])
    def login_status():
        failed = engine.client._login_failed
        return {"user": engine.client.user, "fehler": failed[1] if failed else None,
                "browser_sitzung": engine.client.browser_session, "browser": browser}

    def run_browser_login() -> None:
        from .browserlogin import browser_login
        from .sources.kicktipp import BASE, LOGIN_URL

        try:
            cookies, ua = browser_login(BASE, engine.cfg.runde, LOGIN_URL, Path(engine.cfg.browser_profil or ".browser-profil"),
                                        user=engine.client.user)
            engine.client.use_browser_session(cookies, ua)
            browser.update(status="ok", meldung="Angemeldet – lade die Kicktipp-Daten …")
            engine.refresh(None)
            browser.update(meldung="Angemeldet über den Browser.")
        except Exception as e:
            browser.update(status="fehler", meldung=str(e))

    @app.post("/api/login/browser", dependencies=[Depends(auth)])
    def login_browser(request: Request):
        """Öffnet Edge/Chrome mit der Kicktipp-Anmeldung; danach übernimmt das Tool die Sitzung."""
        local_only(request)
        if browser["status"] != "laeuft":
            browser.update(status="laeuft", meldung="Browserfenster geöffnet – bitte dort bei Kicktipp anmelden.")
            threading.Thread(target=run_browser_login, daemon=True).start()
        return browser

    @app.post("/api/login", dependencies=[Depends(auth)])
    def login(req: LoginRequest, request: Request):
        """Kicktipp-Login neu eingeben: wird geprüft und nur dann in .env gespeichert (nur vom eigenen Rechner)."""
        from .config import save_login
        from .sources.kicktipp import KicktippError

        local_only(request)
        old, old_failed = (engine.client.user, engine.client.password), engine.client._login_failed
        engine.client.set_credentials(req.user.strip(), req.passwort)
        try:
            engine.client.login(password=True)
            engine.client.forget_browser_session()
        except Exception as e:
            # die alten Daten bleiben gültig (bzw. gesperrt), die neuen werden nicht gespeichert
            engine.client.set_credentials(*old)
            engine.client._login_failed = old_failed
            if isinstance(e, KicktippError):
                raise HTTPException(400, str(e))
            raise HTTPException(502, f"Kicktipp nicht erreichbar: {e}")
        if engine.cfg.env_datei:
            save_login(engine.cfg.env_datei, req.user.strip(), req.passwort)
        try:
            engine.refresh(None)
        except Exception:
            pass
        return {"ok": True, "state": engine.state}

    @app.get("/api/mitspieler", dependencies=[Depends(auth)])
    def mitspieler():
        return engine.mitspieler()

    @app.get("/api/abgleich", dependencies=[Depends(auth)])
    def abgleich(spieltag: int | None = None):
        return engine.abgleich(spieltag)

    @app.get("/api/erklaerung", dependencies=[Depends(auth)])
    def erklaerung(key: str | None = None):
        from .explain import explain

        return explain(engine, key)

    @app.get("/api/verlauf", dependencies=[Depends(auth)])
    def verlauf():
        return engine.verlauf()

    @app.post("/api/historie", dependencies=[Depends(auth)])
    def historie(req: HistoryRequest):
        try:
            result = engine.load_history(force=req.alles)
            engine.refresh(None)  # Empfehlungen mit den neuen Profilen
        except Exception as e:
            raise HTTPException(502, f"Historie nicht geladen: {e}")
        return result

    @app.get("/api/rueckblick", dependencies=[Depends(auth)])
    def rueckblick():
        from .rueckblick import rueckblick as rb

        return rb(engine.store.history(), engine.store.recommendations(), engine.me_id, engine.cfg.rules)

    @app.get("/api/review", dependencies=[Depends(auth)])
    def review(spieltag: int | None = None):
        from .review import review as rv

        return rv(engine.store.history(), engine.me_id, spieltag)

    @app.post("/api/quoten", dependencies=[Depends(auth)])
    def quoten(req: OddsRequest):
        from . import quoten as q

        if req.schluessel is not None:
            engine.set_odds_api_key(req.schluessel)
        try:
            return q.run(engine, req.abrufen)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except Exception as e:
            raise HTTPException(502, f"Quoten nicht abrufbar: {e}")

    @app.get("/api/quoten/archiv.csv", dependencies=[Depends(auth)])
    def quoten_archiv():
        import csv
        import io

        cols, rows = engine.store.odds_archive()
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(cols)
        w.writerows([[str(x).replace(".", ",") if isinstance(x, float) else x for x in r] for r in rows])
        # mit BOM, damit Excel die Umlaute richtig liest
        return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="quoten-archiv.csv"'})

    @app.get("/api/releases", dependencies=[Depends(auth)])
    def releases():
        return engine.store.releases()

    return app
