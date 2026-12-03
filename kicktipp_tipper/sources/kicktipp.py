"""Zugriff auf kicktipp.de über die normale Web-Oberfläche (es gibt keine offizielle API).

Liest die Tippabgabe-Seite eines Spieltags (Spiele, Anstoß, eigene Tipps, ggf. Wettquoten)
und schickt das Tippabgabe-Formular ab. Wenn Kicktipp sein HTML ändert, ist hier anzupassen.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, Tag

BASE = "https://www.kicktipp.de"
LOGIN_URL = f"{BASE}/info/profil/login"
BERLIN = ZoneInfo("Europe/Berlin")
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"
BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
}

_ODDS_RE = re.compile(r"(\d+[,.]\d+)\s*/\s*(\d+[,.]\d+)\s*/\s*(\d+[,.]\d+)")
# Rundenquote der Quoten-Punkteregel, angezeigt als "Heim-Remis-Gast", z. B. "3-7-10"
_ROUND_QUOTE_RE = re.compile(r"(?<![\d.,:/])(\d{1,2})\s*-\s*(\d{1,2})\s*-\s*(\d{1,2})(?![\d.,:/])")
_DATE_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{2,4})\s+(\d{1,2}):(\d{2})")


class KicktippError(RuntimeError):
    pass


class KicktippLoginError(KicktippError):
    """Kicktipp hat den Login abgelehnt."""


def _login_message(html: str) -> str | None:
    """Was Kicktipp nach einem abgelehnten Login anzeigt (Fehlertext, Sicherheitsabfrage …)."""
    soup = BeautifulSoup(html, "html.parser")
    low = html.lower()
    if "captcha" in low or "challenge-platform" in low or "cf-turnstile" in low:
        return "Kicktipp verlangt eine Sicherheitsabfrage (Captcha) – bitte über „Im Browser anmelden“ einloggen"
    texts = []
    for el in soup.find_all(class_=re.compile(r"error|fehler|alert|messagebox|meldung|hinweis|warn", re.I)):
        t = " ".join(el.get_text(" ", strip=True).split())
        if 3 < len(t) < 300 and t not in texts:
            texts.append(t)
    return " · ".join(texts[:2]) or None


@dataclass
class KicktippMatch:
    key: str  # Formular-Schlüssel des Spiels, z. B. "1234567" aus spieltippForms[1234567]
    home: str
    away: str
    kickoff: datetime | None
    open: bool  # noch tippbar
    tip_home: int | None = None
    tip_away: int | None = None
    odds: tuple[float, float, float] | None = None  # Buchmacher-Quote 1 / X / 2
    round_quote: tuple[int, int, int] | None = None  # aktuelle Rundenquote Heim-Remis-Gast (Punkte)
    home_field: str | None = None
    away_field: str | None = None


@dataclass
class Matchday:
    index: int | None
    matches: list[KicktippMatch]
    form_action: str | None
    form_fields: list[tuple[str, str]] = field(default_factory=list)  # alle übrigen Formularfelder

    @property
    def tipper_id(self) -> str | None:
        return dict(self.form_fields).get("tipperId")


def _int_or_none(value: str | None) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def _parse_kickoff(text: str, last: datetime | None) -> datetime | None:
    m = _DATE_RE.search(text)
    if not m:
        return last  # Kicktipp lässt die Zeit weg, wenn sie der vorigen Zeile entspricht
    d, mo, y, h, mi = m.groups()
    year = int(y) + (2000 if len(y) == 2 else 0)
    return datetime(year, int(mo), int(d), int(h), int(mi), tzinfo=BERLIN)


def _form_key(name: str) -> str | None:
    m = re.match(r"spieltippForms\[(\d+)\]", name)
    return m.group(1) if m else None


# Spaltenpositionen, falls die Tabelle keine erkennbare Überschrift hat
_DEFAULT_COLUMNS = {"termin": 0, "heim": 1, "gast": 2, "punkteregel": 3, "tipp": 4}


def _column_map(table: Tag) -> dict[str, int]:
    """Spalten über die Überschrift erkennen (name-Attribut oder Text der <th>)."""
    head = table.find("thead") or table
    header_row = next((r for r in head.find_all("tr") if r.find("th")), None)
    if header_row is None:
        return dict(_DEFAULT_COLUMNS)
    found: dict[str, int] = {}
    for idx, th in enumerate(header_row.find_all(["th", "td"], recursive=False)):
        label = f"{th.get('name', '')} {th.get_text(' ', strip=True)}".lower()
        for role, words in (
            ("termin", ("tipptermin", "termin", "datum")),
            ("heim", ("heim",)),
            ("gast", ("gast", "auswärts")),
            ("punkteregel", ("punkteregel", "punkte")),
            ("tipp", ("tipp",)),
        ):
            if role not in found and any(w in label.split() or label.startswith(w) for w in words):
                found[role] = idx
                break
    if "heim" not in found or "gast" not in found:
        return dict(_DEFAULT_COLUMNS)
    return found


def _cell(row: Tag, tds: list[Tag], columns: dict[str, int], role: str, css_class: str) -> Tag | None:
    """Zelle per CSS-Klasse (vom Browser-JavaScript gesetzt) oder per Spaltenposition (Server-HTML)."""
    td = row.find("td", class_=css_class)
    if isinstance(td, Tag):
        return td
    idx = columns.get(role)
    return tds[idx] if idx is not None and idx < len(tds) else None


def parse_tippabgabe(html: str) -> Matchday:
    soup = BeautifulSoup(html, "html.parser")
    form = soup.find("form", id="tippabgabeForm")
    table = soup.find("table", id="tippabgabeSpiele")
    if table is None:
        raise KicktippError("Tippabgabe-Tabelle nicht gefunden – Runde falsch, nicht eingeloggt oder Layout geändert.")

    matches: list[KicktippMatch] = []
    used_fields: set[str] = set()
    last_kickoff = None
    columns = _column_map(table)
    for i, row in enumerate(table.find_all("tr")):
        tds = row.find_all("td", recursive=False)
        home_td = _cell(row, tds, columns, "heim", "col1")
        away_td = _cell(row, tds, columns, "gast", "col2")
        if not isinstance(home_td, Tag) or not isinstance(away_td, Tag):
            continue
        home, away = home_td.get_text(" ", strip=True), away_td.get_text(" ", strip=True)
        if not home or not away:
            continue
        row_text = row.get_text(" ", strip=True)
        last_kickoff = _parse_kickoff(row_text, last_kickoff)

        inputs = [inp for inp in row.find_all("input") if inp.get("name")]
        home_inp = next((x for x in inputs if x["name"].endswith("heimTipp")), None)
        away_inp = next((x for x in inputs if x["name"].endswith("gastTipp")), None)
        if home_inp is None or away_inp is None:
            # Fallback auf Reihenfolge der sichtbaren Eingabefelder
            visible = [x for x in inputs if x.get("type", "text") in ("text", "number", "tel")]
            if len(visible) >= 2:
                home_inp, away_inp = visible[0], visible[1]
        open_ = home_inp is not None and not home_inp.has_attr("disabled")

        key = None
        for x in inputs:
            key = _form_key(x["name"])
            if key:
                break
        key = key or f"row{i}"

        odds = None
        # Aktuelles Layout: <a class="quote quoteheim|quoteremis|quotegast"><span class="quote-text">1.41</span>
        cells = [row.select_one(f".quote{k} .quote-text") for k in ("heim", "remis", "gast")]
        if all(cells):
            try:
                odds = tuple(float(c.get_text(strip=True).replace(",", ".")) for c in cells)
            except ValueError:
                odds = None
        if odds is None:
            m = _ODDS_RE.search(row_text)
            if m:
                odds = tuple(float(v.replace(",", ".")) for v in m.groups())

        round_quote = None
        # Rundenquote steht in der Spalte "Punkteregel" (col3), z. B. "4 - 5 - 10"
        rule_td = _cell(row, tds, columns, "punkteregel", "col3")
        rq = _ROUND_QUOTE_RE.search(rule_td.get_text(" ", strip=True)) if isinstance(rule_td, Tag) else None
        rq = rq or _ROUND_QUOTE_RE.search(_DATE_RE.sub(" ", row_text))
        if rq:
            round_quote = tuple(int(v) for v in rq.groups())

        if open_:
            tip_home = _int_or_none(home_inp.get("value"))
            tip_away = _int_or_none(away_inp.get("value"))
            used_fields.update({home_inp["name"], away_inp["name"]})
        else:
            # Abgelaufene Spiele zeigen den Tipp als Text, z. B. "2:1"
            tip_td = row.find("td", class_="kicktipp-tippabgabe") or _cell(row, tds, columns, "tipp", "col4") or row
            tm = re.search(r"\b(\d+)\s*:\s*(\d+)\b", _DATE_RE.sub(" ", tip_td.get_text(" ", strip=True)))
            tip_home, tip_away = (int(tm.group(1)), int(tm.group(2))) if tm else (None, None)

        matches.append(
            KicktippMatch(
                key=key,
                home=home,
                away=away,
                kickoff=last_kickoff,
                open=open_,
                tip_home=tip_home,
                tip_away=tip_away,
                odds=odds,  # type: ignore[arg-type]
                round_quote=round_quote,  # type: ignore[arg-type]
                home_field=home_inp["name"] if open_ else None,
                away_field=away_inp["name"] if open_ else None,
            )
        )

    index = None
    action = None
    fields: list[tuple[str, str]] = []
    submit_seen = False
    if isinstance(form, Tag):
        action = form.get("action")
        for inp in form.find_all(["input", "select", "button"]):
            name = inp.get("name")
            if not name or name in used_fields or inp.has_attr("disabled"):
                continue
            typ = inp.get("type", "submit" if inp.name == "button" else "text")
            if inp.name == "select":
                opt = inp.find("option", selected=True) or inp.find("option")
                fields.append((name, opt.get("value", "") if opt else ""))
            elif typ in ("checkbox", "radio"):
                if inp.has_attr("checked"):
                    fields.append((name, inp.get("value", "on")))
            elif typ == "submit":
                # Nur den ersten Absende-Knopf mitschicken, wie ein Browser beim Klick
                if not submit_seen:
                    fields.append((name, inp.get("value", "")))
                    submit_seen = True
            else:
                fields.append((name, inp.get("value", "")))
        index = _int_or_none(dict(fields).get("spieltagIndex"))
    if index is None:
        sel = soup.select_one("[name=spieltagIndex] option[selected]")
        index = _int_or_none(sel.get("value")) if sel else None
    return Matchday(index=index, matches=matches, form_action=action, form_fields=fields)


def _save_debug(pages: list[tuple[str, int, str]], filename: str = "kicktipp-login-diagnose.html") -> str | None:
    """Erhaltene Seiten zur Fehlersuche ablegen (enthalten keine Zugangsdaten)."""
    try:
        path = Path(filename).resolve()
        parts = [f"<!-- {url} -> HTTP {code} -->\n{html}" for url, code, html in pages]
        path.write_text("\n\n".join(parts), encoding="utf-8")
        return str(path)
    except OSError:
        return None


class KicktippClient:
    def __init__(self, runde: str, user: str | None, password: str | None, session: requests.Session | None = None,
                 session_file: str | Path | None = None):
        self.runde = runde
        self.user = user
        self.password = password
        self.s = session or requests.Session()
        self.s.headers.update(BROWSER_HEADERS)
        self._logged_in = False
        self._login_failed: tuple | None = None  # ((Nutzer, Passwort), Meldung) des letzten abgelehnten Logins
        # Sitzung aus der Browser-Anmeldung (Cookies + User-Agent), überdauert Neustarts
        self.session_file = Path(session_file) if session_file else None
        self._saved_cookies: dict | None = None
        if self.session_file and self.session_file.exists():
            try:
                data = json.loads(self.session_file.read_text(encoding="utf-8"))
                self.use_browser_session(data["cookies"], data.get("user_agent"), save=False)
            except (OSError, ValueError, KeyError):
                pass

    def use_browser_session(self, cookies: list[dict], user_agent: str | None, save: bool = True) -> None:
        """Cookies einer Anmeldung im Browser übernehmen."""
        for c in cookies:
            self.s.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))
        if user_agent:
            self.s.headers["User-Agent"] = user_agent
        self._logged_in = True
        self._login_failed = None
        if save:
            self._save_session()

    @property
    def browser_session(self) -> bool:
        return bool(self.session_file and self.session_file.exists())

    def _save_session(self) -> None:
        if not self.session_file:
            return
        cookies = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path} for c in self.s.cookies]
        key = {(c["name"], c["domain"]): c["value"] for c in cookies}
        if key == self._saved_cookies:
            return
        try:
            self.session_file.write_text(json.dumps({"cookies": cookies, "user_agent": self.s.headers.get("User-Agent")}),
                                         encoding="utf-8")
            self._saved_cookies = key
        except OSError:
            pass

    def forget_browser_session(self) -> None:
        if self.session_file and self.session_file.exists():
            self.session_file.unlink()
        self._saved_cookies = None

    def _login_urls(self) -> list[str]:
        return [LOGIN_URL, f"{BASE}/{self.runde}/profil/login"]

    @staticmethod
    def _find_login_form(html: str) -> Tag | None:
        """Das Formular mit Passwortfeld – unabhängig von seiner id."""
        soup = BeautifulSoup(html, "html.parser")
        form = soup.find("form", id="loginFormular")
        if isinstance(form, Tag):
            return form
        for form in soup.find_all("form"):
            if form.find("input", attrs={"type": "password"}):
                return form
        return None

    def set_credentials(self, user: str, password: str) -> None:
        self.user, self.password = user, password
        self._logged_in = False
        self._login_failed = None

    def login(self, password: bool = False) -> None:
        """password=True: ausdrücklich mit E-Mail und Passwort anmelden, auch wenn eine Browser-Sitzung besteht."""
        if self.browser_session and not password:
            # Mit Browser-Anmeldung kein Passwort-Login probieren: Kicktipp verlangt dort eine Sicherheitsabfrage
            raise KicktippLoginError("Die Kicktipp-Sitzung ist abgelaufen – bitte noch einmal „Im Browser anmelden“.")
        if not self.user or not self.password:
            raise KicktippLoginError("Kicktipp-Login fehlt – bitte E-Mail und Passwort eingeben.")
        failed = getattr(self, "_login_failed", None)
        if failed and failed[0] == (self.user, self.password):
            # nicht immer wieder mit denselben Daten probieren – sonst sperrt Kicktipp womöglich das Konto
            raise KicktippLoginError(failed[1])
        form, page_url, pages = None, LOGIN_URL, []
        for url in self._login_urls():
            r = self.s.get(url, timeout=30)
            pages.append((url, r.status_code, r.text))
            form = self._find_login_form(r.text)
            if form is not None:
                page_url = r.url or url
                break
        if form is None:
            dump = _save_debug(pages)
            raise KicktippError(
                "Login-Formular nicht gefunden. Kicktipp hat eine andere Seite geliefert"
                + (f" – gespeichert in {dump}." if dump else ".")
            )

        data = {}
        for inp in form.find_all("input"):
            name = inp.get("name")
            if not name or inp.get("type") in ("submit", "button", "image", "checkbox"):
                continue
            data[name] = inp.get("value", "")
        pw_field = form.find("input", attrs={"type": "password"})
        user_field = form.find("input", attrs={"name": "kennung"}) or next(
            (i for i in form.find_all("input") if i.get("type", "text") in ("text", "email") and i.get("name")), None
        )
        if pw_field is None or user_field is None or not pw_field.get("name"):
            raise KicktippError("Login-Formular hat unerwartete Felder.")
        data[user_field["name"]] = self.user
        data[pw_field["name"]] = self.password
        for cb in form.find_all("input", attrs={"type": "checkbox"}):  # z. B. "angemeldet bleiben"
            if cb.get("name"):
                data[cb["name"]] = cb.get("value", "on")
        r = self.s.post(urljoin(page_url, form.get("action") or page_url), data=data, timeout=30)
        r.raise_for_status()
        if self._find_login_form(r.text) is not None:
            hint = _login_message(r.text)
            dump = _save_debug([(r.url, r.status_code, r.text)])
            msg = ("Login bei Kicktipp fehlgeschlagen – "
                   + (f"Kicktipp meldet: „{hint}“." if hint else "E-Mail oder Passwort stimmen nicht (Passwort geändert?).")
                   + " Das Tool versucht es nicht erneut, bis du den Login neu eingibst."
                   + (f" Seite gespeichert in {dump}." if dump else ""))
            self._login_failed = ((self.user, self.password), msg)
            raise KicktippLoginError(msg)
        self._login_failed = None
        self._logged_in = True

    def _get(self, url: str, **params) -> str:
        if not self._logged_in:
            self.login()
        r = self.s.get(url, params=params, timeout=30)
        if "tippabgabeSpiele" not in r.text and self._find_login_form(r.text) is not None:
            self._logged_in = False
            self.login()  # Sitzung abgelaufen
            r = self.s.get(url, params=params, timeout=30)
        r.raise_for_status()
        if self._logged_in:
            self._save_session()  # von Kicktipp erneuerte Cookies merken
        return r.text

    def tippabgabe_url(self) -> str:
        return f"{BASE}/{self.runde}/tippabgabe"

    def matchday(self, index: int | None = None) -> Matchday:
        params = {"spieltagIndex": index} if index is not None else {}
        html = self._get(self.tippabgabe_url(), **params)
        try:
            md = parse_tippabgabe(html)
        except KicktippError:
            md = None
        if md is None or not md.matches:
            dump = _save_debug([(self.tippabgabe_url(), 200, html)], "kicktipp-tippabgabe-diagnose.html")
            raise KicktippError(
                "Auf der Tippabgabe-Seite wurden keine Spiele erkannt"
                + (f" – Seite gespeichert in {dump}." if dump else ".")
            )
        return md

    def tippuebersicht(self, index: int) -> "Overview":
        url = f"{BASE}/{self.runde}/tippuebersicht"
        html = self._get(url, spieltagIndex=index)
        try:
            ov = parse_tippuebersicht(html)
        except KicktippError:
            ov = None
        if ov is None or not ov.matches or not ov.members:
            dump = _save_debug([(url, 200, html)], "kicktipp-tippuebersicht-diagnose.html")
            raise KicktippError(
                "In der Tippübersicht wurden keine Tipps erkannt" + (f" – Seite gespeichert in {dump}." if dump else ".")
            )
        return ov

    def submit(self, index: int | None, tips: dict[str, tuple[int, int]]) -> Matchday:
        """Tipps abgeben. tips: Spiel-Schlüssel -> (heim, gast). Gibt den Spieltag nach dem Speichern zurück."""
        md = self.matchday(index)
        by_key = {m.key: m for m in md.matches}
        data: list[tuple[str, str]] = list(md.form_fields)
        for m in md.matches:
            if not m.open:
                continue
            h, a = tips.get(m.key, (m.tip_home, m.tip_away))
            data.append((m.home_field, "" if h is None else str(h)))  # type: ignore[arg-type]
            data.append((m.away_field, "" if a is None else str(a)))  # type: ignore[arg-type]
        closed = [k for k in tips if k in by_key and not by_key[k].open]
        if closed:
            raise KicktippError(f"Spiel(e) nicht mehr tippbar: {', '.join(closed)}")
        unknown = [k for k in tips if k not in by_key]
        if unknown:
            raise KicktippError(f"Spiel(e) nicht auf dem Spieltag gefunden: {', '.join(unknown)}")
        action = urljoin(self.tippabgabe_url(), md.form_action or self.tippabgabe_url())
        r = self.s.post(action, data=data, timeout=30)
        r.raise_for_status()
        after = self.matchday(md.index if md.index is not None else index)
        saved = {m.key: (m.tip_home, m.tip_away) for m in after.matches}
        wrong = [k for k, v in tips.items() if saved.get(k) != tuple(v)]
        if wrong:
            raise KicktippError(f"Kicktipp hat folgende Tipps nicht übernommen: {', '.join(wrong)}")
        return after


# ---- Tippübersicht (Tipps aller Mitspieler, sichtbar nach Ablauf der Tippzeit) ----------------
@dataclass
class HistMatch:
    key: str  # tippspielId, gleiche Nummer wie spieltippForms[...] in der Tippabgabe
    home: str
    away: str
    kickoff: datetime | None
    result: tuple[int, int] | None  # Endergebnis, None solange nicht abgepfiffen
    round_quote: tuple[int, int, int] | None  # endgültige Rundenquote Heim-Remis-Gast


@dataclass
class MemberTips:
    member_id: str
    name: str
    tips: list[tuple[int, int] | None]  # je Spiel in der Reihenfolge von matches
    points: list[int | None]
    total: int | None
    matchday_points: int | None = None
    abgegeben: list[bool] = field(default_factory=list)  # auch verdeckte Tipps ("-:-") vor Anpfiff


@dataclass
class Overview:
    index: int | None
    matches: list[HistMatch]
    members: list[MemberTips]


_TIP_RE = re.compile(r"^(\d+)\s*:\s*(\d+)$")


def parse_tippuebersicht(html: str) -> Overview:
    soup = BeautifulSoup(html, "html.parser")
    plan = soup.find("table", id="spielplanSpiele")
    ranking = soup.find("table", id="ranking")
    if not isinstance(plan, Tag) or not isinstance(ranking, Tag):
        raise KicktippError("Tippübersicht nicht erkannt (Spielplan oder Rangliste fehlt).")

    columns = _column_map(plan)
    if "ergebnis" not in columns:
        columns.update({"ergebnis": 3, "punkteregel": 4})
    header = next((r for r in plan.find_all("tr") if r.find("th")), None)
    if header is not None:
        for idx, th in enumerate(header.find_all(["th", "td"], recursive=False)):
            label = f"{th.get('name', '')} {th.get_text(' ', strip=True)}".lower()
            if "ergebnis" in label:
                columns["ergebnis"] = idx
            elif "punkteregel" in label:
                columns["punkteregel"] = idx

    matches: list[HistMatch] = []
    index = None
    last_kickoff = None
    body = plan.find("tbody") or plan
    for row in body.find_all("tr"):
        tds = row.find_all("td", recursive=False)
        if len(tds) < 3:
            continue
        home_td = _cell(row, tds, columns, "heim", "col1")
        away_td = _cell(row, tds, columns, "gast", "col2")
        if home_td is None or away_td is None:
            continue
        url = row.get("data-url", "") or ""
        km = re.search(r"tippspielId=(\d+)", url)
        im = re.search(r"spieltagIndex=(\d+)", url)
        if im:
            index = int(im.group(1))
        time_td = _cell(row, tds, columns, "termin", "col0")
        last_kickoff = _parse_kickoff(time_td.get_text(" ", strip=True) if time_td else "", last_kickoff)
        result = None
        res_td = tds[columns["ergebnis"]] if columns["ergebnis"] < len(tds) else None
        if isinstance(res_td, Tag):
            final = res_td.select_one(".kicktipp-abpfiff") or res_td
            h, a = final.select_one(".kicktipp-heim"), final.select_one(".kicktipp-gast")
            if h and a and h.get_text(strip=True).isdigit() and a.get_text(strip=True).isdigit():
                result = (int(h.get_text(strip=True)), int(a.get_text(strip=True)))
        rq = None
        rule_td = tds[columns["punkteregel"]] if columns["punkteregel"] < len(tds) else None
        if isinstance(rule_td, Tag):
            mq = _ROUND_QUOTE_RE.search(rule_td.get_text(" ", strip=True))
            rq = tuple(int(v) for v in mq.groups()) if mq else None
        matches.append(
            HistMatch(
                key=km.group(1) if km else f"{index}:{len(matches)}",
                home=home_td.get_text(" ", strip=True),
                away=away_td.get_text(" ", strip=True),
                kickoff=last_kickoff,
                result=result,
                round_quote=rq,  # type: ignore[arg-type]
            )
        )

    members: list[MemberTips] = []
    for row in (ranking.find("tbody") or ranking).find_all("tr"):
        mid = row.get("data-teilnehmer-id")
        name_el = row.select_one(".mg_name") or row.find("td", class_="name")
        if not mid or name_el is None:
            continue
        tips: list[tuple[int, int] | None] = []
        points: list[int | None] = []
        submitted: list[bool] = []
        for i in range(len(matches)):
            td = row.find("td", class_=f"ereignis{i}")
            if not isinstance(td, Tag):
                tips.append(None)
                points.append(None)
                submitted.append(False)
                continue
            # Vor Anpfiff zeigt Kicktipp abgegebene Tipps verdeckt als "-:-"
            submitted.append(bool(re.match(r"^(-\s*:\s*-|\d+\s*:\s*\d+)", td.get_text(strip=True))))
            sub = td.find("sub")
            pts = int(sub.get_text(strip=True)) if sub and sub.get_text(strip=True).isdigit() else None
            text = "".join(t for t in td.find_all(string=True, recursive=False)).strip()
            m = _TIP_RE.match(text)
            tips.append((int(m.group(1)), int(m.group(2))) if m else None)
            points.append(pts if m else None)
        total_el = row.find("td", class_="gesamtpunkte")
        total = _int_or_none(total_el.get_text(strip=True)) if total_el else None
        day_el = row.find("td", class_="spieltagspunkte")
        day = _int_or_none(day_el.get_text(strip=True)) if day_el else None
        members.append(MemberTips(mid, name_el.get_text(" ", strip=True), tips, points, total, day, submitted))
    return Overview(index=index, matches=matches, members=members)
