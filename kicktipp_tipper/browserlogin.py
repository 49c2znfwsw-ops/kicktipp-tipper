"""Anmeldung bei Kicktipp über einen echten Browser.

Verlangt Kicktipp beim Login eine Sicherheitsabfrage (Captcha), kann das Tool sich nicht selbst anmelden.
Dann öffnet es ein Browserfenster (Edge, sonst Chrome) mit der Kicktipp-Anmeldung. Du meldest dich dort
selbst an und löst die Abfrage; danach übernimmt das Tool die Sitzung (Cookies) und schließt das Fenster.
Das Browserprofil bleibt im Programmordner (.browser-profil), damit „angemeldet bleiben“ erhalten bleibt.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

BROWSER_KANAELE = ("msedge", "chrome")


class BrowserLoginError(RuntimeError):
    pass


def _launch(p, profile: Path):
    """Edge oder Chrome des Rechners starten; KICKTIPP_BROWSER = Pfad zu einem anderen Chromium (Tests)."""
    opts = {"headless": False, "viewport": None, "args": ["--start-maximized"]}
    exe = os.environ.get("KICKTIPP_BROWSER")
    if exe:
        return p.chromium.launch_persistent_context(str(profile), executable_path=exe,
                                                    headless=os.environ.get("KICKTIPP_BROWSER_HEADLESS") == "1",
                                                    viewport=None)
    errors = []
    for channel in BROWSER_KANAELE:
        try:
            return p.chromium.launch_persistent_context(str(profile), channel=channel, **opts)
        except Exception as e:  # Kanal nicht installiert
            errors.append(f"{channel}: {str(e).splitlines()[0]}")
    raise BrowserLoginError("Weder Microsoft Edge noch Google Chrome gefunden (" + "; ".join(errors) + ").")


def _has_password_field(page) -> bool:
    try:
        return page.locator("input[type=password]").count() > 0
    except Exception:
        return True  # Seite lädt gerade


def browser_login(base: str, runde: str, login_url: str, profile: Path, user: str | None = None,
                  timeout_s: float = 300) -> tuple[list[dict], str]:
    """Öffnet die Anmeldung und wartet, bis du angemeldet bist. Gibt Cookies und User-Agent des Browsers zurück."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise BrowserLoginError("Die Browser-Anmeldung braucht das Paket „playwright“ – bitte das Programm neu starten, "
                                "dann wird es installiert.") from e
    profile.mkdir(parents=True, exist_ok=True)
    target = f"{base}/{runde}/tippabgabe"
    with sync_playwright() as p:
        ctx = _launch(p, profile)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            # Ist das Profil noch angemeldet, reicht der Aufruf der Tippabgabe
            page.goto(target, wait_until="domcontentloaded")
            if _has_password_field(page) or "/login" in page.url:
                page.goto(login_url, wait_until="domcontentloaded")
                if user:
                    try:
                        page.locator("input[type=email], input[name=kennung]").first.fill(user, timeout=3000)
                    except Exception:
                        pass
                deadline = time.monotonic() + timeout_s
                while True:
                    if time.monotonic() > deadline:
                        raise BrowserLoginError("Die Anmeldung im Browser hat zu lange gedauert – bitte noch einmal.")
                    if not ctx.pages:
                        raise BrowserLoginError("Das Browserfenster wurde geschlossen, bevor die Anmeldung fertig war.")
                    page = ctx.pages[-1]
                    try:
                        page.wait_for_timeout(1000)
                    except Exception:
                        continue
                    if "/login" not in page.url and not _has_password_field(page):
                        break
                page.goto(target, wait_until="domcontentloaded")
                if _has_password_field(page):
                    raise BrowserLoginError("Nach der Anmeldung zeigt Kicktipp immer noch die Anmeldeseite – bitte noch einmal.")
            ua = page.evaluate("navigator.userAgent")
            cookies = [c for c in ctx.cookies() if "kicktipp" in c.get("domain", "") or c.get("domain", "").strip(".") in base]
            return cookies, ua
        finally:
            try:
                ctx.close()
            except Exception:
                pass
