"""Translations of the web pages (T-317).

The main check builds a made-up language from meshhound/locale/meshhound.pot in which every string reads ⟦like
this⟧, switches an instance to it and opens every page as an admin, a plain user and a visitor, with a (fake) radio
connected. Any visible text or attribute left outside ⟦ ⟧ is a string that doesn't go through the catalog.
"""

from __future__ import annotations

import ast
import dataclasses
import gettext
import html
import json
import re
import struct
import time
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from meshhound import auth, i18n, tz
from meshhound.monitors import TYPES
from meshhound.web import api
from meshhound.web.app import COOKIE, create_app
from tests.fakeradio import ADV_REPEATER, ADV_ROOM, FakeCompanion
from tests.test_route_security import PASSWORD, ROUTES, build_world

REPO = Path(__file__).resolve().parents[1]
POT = REPO / "meshhound" / "locale" / "meshhound.pot"
PSEUDO = "xx"  # the made-up language's code
OPEN, CLOSE = "⟦", "⟧"


# --- a catalog for the made-up language, with the standard library only --------------------------------------------


def read_pot(path: Path) -> list[tuple[str, str | None]]:
    """(msgid, msgid_plural or None) for every message in a .pot file."""
    out, key, cur = [], None, {}

    def unquote(s: str) -> str:
        return ast.literal_eval(s)  # a PO string is a C-style string, which a Python literal also reads

    def done():
        if cur.get("msgid"):
            out.append((cur["msgid"], cur.get("msgid_plural")))

    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"(msgid_plural|msgid|msgstr(?:\[\d+\])?)\s+(\".*\")$", line)
        if m:
            if m.group(1) == "msgid":
                done()
                cur = {}
            key = m.group(1)
            cur[key] = unquote(m.group(2))
        elif line.startswith('"') and key:
            cur[key] += unquote(line)
    done()
    return out


def write_mo(path: Path, catalog: dict[str, str]) -> None:
    """A GNU .mo file (little-endian, no hash table) holding `catalog`."""
    keys = sorted(catalog)
    ids = [k.encode() for k in keys]
    strs = [catalog[k].encode() for k in keys]
    start = 7 * 4 + 16 * len(keys)  # header, then the two tables of (length, offset)
    id_table, str_table, blob = [], [], b""
    for b in ids:
        id_table += [len(b), start + len(blob)]
        blob += b + b"\0"
    for b in strs:
        str_table += [len(b), start + len(blob)]
        blob += b + b"\0"
    header = struct.pack("<7I", 0x950412DE, 0, len(keys), 7 * 4, 7 * 4 + 8 * len(keys), 0, 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        header + struct.pack(f"<{len(id_table)}I", *id_table) + struct.pack(f"<{len(str_table)}I", *str_table) + blob
    )


def build_pseudo(locale_dir: Path, wrap=lambda s: OPEN + s + CLOSE) -> None:
    catalog = {"": "Content-Type: text/plain; charset=UTF-8\nPlural-Forms: nplurals=2; plural=(n != 1);\n"}
    for msgid, plural in read_pot(POT):
        if plural is None:
            catalog[msgid] = wrap(msgid)
        else:
            catalog[msgid + "\0" + plural] = wrap(msgid) + "\0" + wrap(plural)
    write_mo(locale_dir / PSEUDO / "LC_MESSAGES" / "meshhound.mo", catalog)


@pytest.fixture
def pseudo(tmp_path, monkeypatch):
    """The made-up language, installed in a locale folder of its own for this test."""
    locale_dir = tmp_path / "locale"
    build_pseudo(locale_dir)
    monkeypatch.setattr(i18n, "LOCALE_DIR", str(locale_dir))
    monkeypatch.setattr(i18n, "_cache", {})
    monkeypatch.setattr(i18n, "_languages", {})
    return locale_dir


# --- what counts as untranslated -------------------------------------------------------------------------------------

SKIP_TAGS = {"script", "style", "code", "pre", "textarea", "datalist"}  # code, commands and time-zone names
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
ATTRS = ("title", "aria-label", "placeholder", "alt", "data-confirm", "data-copied")


class Visible(HTMLParser):
    """The text a person sees or hears on a page: text nodes and the attributes in ATTRS, except inside SKIP_TAGS,
    class="mono" (addresses, keys, paths) and translate="no" (user-entered values like an Apprise URL)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.texts: list[str] = []
        self.stack: list[tuple[str, bool]] = []
        self.js_text = ""
        self._in_js_text = False

    def skipping(self) -> bool:
        return bool(self.stack) and self.stack[-1][1]

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        skip = self.skipping() or tag in SKIP_TAGS or "mono" in a.get("class", "").split() or a.get("translate") == "no"
        self._in_js_text = tag == "script" and a.get("id") == "mh-text"
        if not skip:
            self.texts += [a[k] for k in ATTRS if a.get(k)]
            if tag == "input" and a.get("type") in ("submit", "button") and a.get("value"):
                self.texts.append(a["value"])
        if tag not in VOID:
            self.stack.append((tag, skip))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        self._in_js_text = False

    def handle_data(self, data):
        if self._in_js_text:
            self.js_text += data
        elif not self.skipping():
            self.texts.append(data)


def strip_spans(text: str) -> str:
    """Take out every ⟦…⟧, inner ones first (a translated string can hold another, like a translated state)."""
    while True:
        out = re.sub(f"{OPEN}[^{OPEN}{CLOSE}]*{CLOSE}", " ", text)
        if out == text:
            return out
        text = out


def strings_in(obj) -> set[str]:
    """Every string inside a structure of dicts, lists, tuples and dataclasses."""
    if isinstance(obj, str):
        return {obj}
    if dataclasses.is_dataclass(obj):
        obj = dataclasses.asdict(obj)
    if isinstance(obj, dict):
        return set().union(*(strings_in(v) for v in obj.values())) if obj else set()
    if isinstance(obj, (list, tuple, set)):
        return set().union(*(strings_in(v) for v in obj)) if obj else set()
    return set()


# Text that is meant to stay as it is, so the check removes it before it looks for letters:
#  - the brand name;
#  - what the fixtures typed or the app stored: monitor, target, user, token and window names, tags, check results,
#    the event log and sent alerts (English by design, like mesh and Apprise messages), radio, node and channel names;
#  - monitor type labels and their fields, which stay English for now (T-317 leaves them out);
#  - the API reference rows, which come from the OpenAPI schema (the API itself is English);
#  - time-zone names and each language's own name in the picker;
#  - numbers with units and durations the code writes (12 ms, 2h05m, -7.5 dB), units on their own (a column
#    headed "ms") and the LoRa radio abbreviations (SNR, RSSI, BW, SF), which read the same in every language;
#  - the browser name of a session (auth.describe_agent: names of browsers and systems).
BRAND = ("MeshHound", "Mesh", "Hound")  # the logo writes it in two parts
UNITS = re.compile(
    r"(?<![\w.])[-+]?\d[\d.,:]*\s?(?:ms|s|m|h|d|V|mV|dB|dBm|MHz|kHz|B|KB|kB|MB|GB|%)?(?![\w])"
    r"|\b(?:\d+[dhms])+\b|\b(?:UTC|ms|dB|dBm|MHz|SNR|RSSI|BW|SF)\b|\bv\d[\w.]*"
)


def fixture_strings(w, client, fake) -> set[str]:
    rows = w.sql(
        """SELECT name FROM monitors UNION SELECT tags FROM monitors UNION SELECT name FROM targets
        UNION SELECT username FROM users UNION SELECT name FROM api_tokens UNION SELECT name FROM maintenance
        UNION SELECT tag FROM maintenance UNION SELECT msg FROM results UNION SELECT last_msg FROM monitor_state
        UNION SELECT text FROM events UNION SELECT source FROM events UNION SELECT body FROM outbox
        UNION SELECT last_error FROM outbox UNION SELECT title FROM outbox UNION SELECT cause FROM incidents
        UNION SELECT text FROM mesh_messages UNION SELECT sender FROM mesh_messages UNION SELECT name FROM mesh_nodes
        UNION SELECT browser FROM push_subs UNION SELECT agent FROM sessions UNION SELECT acked_by FROM incidents"""
    )
    out = {r[0] for r in rows if r[0]}
    out |= {auth.describe_agent(r[0]) for r in w.sql("SELECT agent FROM sessions")}
    out |= {fake.name, "Fake Board"} | {c.name for c in fake.contacts.values()} | {n for n, _ in fake.channels}
    out |= {t.strip() for s in list(out) for t in s.split(",")}
    out |= strings_in({k: {kk: vv for kk, vv in v.items() if not callable(vv)} for k, v in TYPES.items()})
    for e in api.endpoints(api.api_schema(client.app)):
        out |= {e["summary"], e["description"]} | {str(v) for p in e["params"] for v in (p["in"], p["type"])}
    out |= set(tz.zone_names()) | {tz.server_zone_name()}
    out |= set(i18n.NAMES.values()) | {PSEUDO}
    return {s for s in out if s}


def untranslated(page: str, allowed: set[str]) -> list[str]:
    """Lines of visible text, outside ⟦ ⟧, that still have letters once the allowed text is taken out."""
    v = Visible()
    v.feed(page)
    v.close()
    texts = v.texts
    if v.js_text:
        texts += [str(x) for x in strings_in(json.loads(v.js_text))]
    doc = strip_spans("\n".join(html.unescape(t) for t in texts))
    bad = []
    if OPEN in doc or CLOSE in doc:
        bad.append("unbalanced ⟦ ⟧: " + doc[max(0, doc.find(OPEN) - 40) : doc.find(OPEN) + 40])
    doc = "\n".join(line for line in doc.splitlines() if line.strip() not in allowed)  # "A" (a DNS record type)
    for s in sorted((s for s in allowed if len(s) > 2), key=len, reverse=True):
        if s in doc:
            doc = doc.replace(s, " ")
    for b in BRAND:
        doc = doc.replace(b, " ")
    doc = UNITS.sub(" ", doc)
    bad += [line.strip() for line in doc.splitlines() if re.search(r"[^\W\d_]", line)]
    return bad


# --- the check -------------------------------------------------------------------------------------------------------


def wait(pred, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(0.05)


@pytest.fixture
def world(tmp_path, pseudo):
    """An instance in the made-up language, with a fake radio that has contacts, a room and a private channel."""
    with TestClient(create_app(str(tmp_path / "t.db"), str(tmp_path))) as c:
        fake = FakeCompanion(name="Base Radio")
        fake.add_contact("Alice Phone")
        fake.add_contact("Hill Repeater", type=ADV_REPEATER)
        fake.add_contact("Club Room", type=ADV_ROOM)
        fake.set_channel(1, "Ops channel")
        c.portal.call(fake.start)
        try:
            w = build_world(c, str(tmp_path / "t.db"))
            admin_csrf = w.sessions["admin"][1]
            radio = {"type": "tcp", "host": "127.0.0.1", "port": str(fake.port)}
            w.call("POST", "/radio/settings", "admin", admin_csrf, data=radio)
            wait(lambda: c.app.state.hub.radio.connected)
            page = w.call("GET", "/settings", "admin").text
            assert 'name="language"' in page and f'value="{PSEUDO}"' in page  # the picker shows with two languages
            general = {"instance_name": "Home lab", "retention_days": "90", "raw_retention_days": "7"}
            r = w.call("POST", "/settings/general", "admin", admin_csrf, data={**general, "language": PSEUDO})
            assert r.status_code == 303
            assert c.app.state.language == PSEUDO
            # the node in build_world, heard with a signal, at a made-up position, with a neighbour (T-307)
            now, node = time.time(), w.ids["node"]
            w.sql("UPDATE mesh_nodes SET lat=45.0, lon=-100.0, snr=5.5, path_len=1 WHERE pubkey=?", (node,))
            for i in range(3):
                w.sql(
                    "INSERT INTO mesh_heard(pubkey, ts, kind, snr, rssi, hops) VALUES(?, ?, 'advert', ?, -95, 1)",
                    (node, now - 600 * i, 5.0 + i),
                )
                w.sql(
                    "INSERT INTO mesh_heard_hourly VALUES(?, ?, 1, ?, 1, -95, 1)",
                    (node, int(now // 3600 - i) * 3600, 5.0 + i),
                )
            w.sql(
                "INSERT INTO mesh_neighbours(pubkey, prefix, snr, secs_ago, asked) VALUES(?, 'cdcdcdcd', 3.25, 90, ?)",
                (node, now),
            )
            yield w, fake
        finally:
            c.portal.call(fake.stop)


def crawl(w, who: str | None, starts: list[str]) -> dict[str, str]:
    """Every HTML page reachable from `starts` by links, as `who` (None: not logged in)."""
    c, pages, todo = w.client, {}, list(starts)
    while todo:
        url = todo.pop()
        if url in pages or len(pages) > 300:
            continue
        c.cookies.clear()
        if who:
            c.cookies.set(COOKIE, w.sessions[who][0])
        r = c.get(url, follow_redirects=False)
        pages[url] = r.text if r.headers.get("content-type", "").startswith("text/html") else ""
        if not pages[url]:
            continue
        for u in re.findall(r'\bhref="(/[^"#]*)', r.text):
            u = html.unescape(u)
            if not u.startswith(("/static/", "/api/", "/metrics", "/settings/export", "/settings/backups/")):
                todo.append(u)
    return {u: p for u, p in pages.items() if p}


def test_every_page_goes_through_the_catalog(world):
    w, fake = world
    starts = [s.format(**w.ids) for (m, _), (_, samples) in ROUTES.items() if m == "GET" for s in samples]
    starts += ["/no-such-page", "/monitors/999999", "/login", "/offline"]
    seen = {"admin": crawl(w, "admin", starts), "viewer": crawl(w, "viewer", starts), "visitor": crawl(w, None, starts)}
    # a flash message after a form, and the pages only a form answers with
    t = w.sessions["admin"][1]
    w.call("POST", "/settings/general", "admin", t, data={"instance_name": "Home lab"})
    seen["admin"]["(flash)"] = w.client.get("/settings").text  # the same session, with the flash cookie
    assert 'class="flash"' in seen["admin"]["(flash)"]
    r = w.call("POST", "/settings/api-tokens/new", "admin", t, data={"name": "Grafana"})
    seen["admin"]["(new API token)"] = r.text
    r = w.call("POST", "/radio/channel", "admin", t, data={"idx": "2", "name": "Alerts"})
    assert r.status_code == 200 and fake.channels[2][0] == "Alerts"
    seen["admin"]["(new channel)"] = r.text
    kuma = {"monitorList": [{"name": "Printer", "type": "ping", "hostname": "192.168.1.20"}], "notificationList": []}
    r = w.call("POST", "/settings/import-kuma", "admin", t, files={"file": ("k.json", json.dumps(kuma))})
    assert r.status_code == 200 and "Printer" in r.text
    seen["admin"]["(Uptime Kuma import)"] = r.text
    r = w.call("POST", "/account/2fa", "viewer", w.sessions["viewer"][1], data={"do": "start", "current": PASSWORD})
    assert r.status_code == 200 and 'id="f-key"' in r.text
    seen["viewer"]["(two-step setup)"] = r.text
    seen["visitor"]["(wrong password)"] = w.client.post("/login", data={"username": "admin", "password": "nope"}).text
    allowed = fixture_strings(w, w.client, fake)
    problems = []
    for who, pages in seen.items():
        assert pages, who
        for url, page in sorted(pages.items()):
            assert f'<html lang="{PSEUDO}"' in page, (who, url)
            problems += [f"{who} {url}: {line}" for line in untranslated(page, allowed)]
    assert len(seen["admin"]) > 30, sorted(seen["admin"])
    assert not problems, "text outside the catalog:\n" + "\n".join(sorted(set(problems)))


def test_the_checker_finds_english(pseudo):
    """The check above would notice a string that isn't wrapped, an attribute, and a JSON value for the script."""
    page = (
        '<html><body><p>⟦Hello <b>there</b>⟧</p><p>Plain English</p><button title="Delete it">⟦x⟧</button>'
        '<code>curl -X POST</code><span class="mono">192.168.1.10</span><input translate="no" placeholder="ntfy://x">'
        '<script type="application/json" id="mh-text">{"a": "⟦ok⟧", "b": "Not wrapped"}</script>'
        "<p>12 ms · 2h05m · Backup job</p></body></html>"
    )
    assert untranslated(page, {"Backup job"}) == ["Plain English", "Delete it", "Not wrapped"]


# --- the language setting ---------------------------------------------------------------------------------------------


def test_english_only_hides_the_picker_and_falls_back(tmp_path, monkeypatch):
    monkeypatch.setattr(i18n, "LOCALE_DIR", str(tmp_path / "none"))
    monkeypatch.setattr(i18n, "_cache", {})
    monkeypatch.setattr(i18n, "_languages", {})
    assert i18n.available() == {"en": "English"}
    with TestClient(create_app(str(tmp_path / "e.db"), str(tmp_path))) as c:
        w = build_world(c, str(tmp_path / "e.db"), plain_users=False)
        page = w.call("GET", "/settings", "admin").text
        assert 'name="language"' not in page and '<html lang="en"' in page
        # a language without a catalog is refused, and a stored one that has gone falls back to English
        w.call("POST", "/settings/general", "admin", w.sessions["admin"][1], data={"language": "de"})
        assert c.app.state.language == "en"
        c.app.state.language = "de"
        page = w.call("GET", "/settings", "admin").text
        assert '<html lang="en"' in page and "Keep history for (days)" in page


def test_language_survives_a_restart_and_untranslated_strings_stay_english(tmp_path, monkeypatch):
    locale_dir = tmp_path / "locale"
    # a catalog with one string: everything else stays English
    write_mo(
        locale_dir / "de" / "LC_MESSAGES" / "meshhound.mo",
        {"": "Content-Type: text/plain; charset=UTF-8\n", "Settings": "Einstellungen"},
    )
    monkeypatch.setattr(i18n, "LOCALE_DIR", str(locale_dir))
    monkeypatch.setattr(i18n, "_cache", {})
    monkeypatch.setattr(i18n, "_languages", {})
    assert i18n.available() == {"en": "English", "de": "Deutsch"}
    with TestClient(create_app(str(tmp_path / "d.db"), str(tmp_path))) as c:
        w = build_world(c, str(tmp_path / "d.db"), plain_users=False)
        w.call("POST", "/settings/general", "admin", w.sessions["admin"][1], data={"language": "de"})
        cookie = w.sessions["admin"][0]
    with TestClient(create_app(str(tmp_path / "d.db"), str(tmp_path))) as c:
        c.cookies.set(COOKIE, cookie)
        page = c.get("/settings").text
        assert '<html lang="de"' in page and "<h1>Einstellungen</h1>" in page and "Keep history for (days)" in page
        assert '<option value="de" lang="de" selected>Deutsch</option>' in page
        assert c.get("/api/status").json()["monitors"][0]["status"] == "pending"  # the API keeps its codes


def test_outside_a_request_everything_is_english(pseudo):
    """The hub, the CLI, the event log and mesh or Apprise messages never pick up the page language."""
    assert i18n.current() == "en" and i18n._("Saved.") == "Saved."
    token = i18n.activate(PSEUDO)
    try:
        assert i18n._("Saved.") == "⟦Saved.⟧" and i18n.word("up") == "⟦up⟧" and i18n.word("Backups") == "Backups"
        assert i18n.ngettext("Paused %(num)s monitor.", "Paused %(num)s monitors.", 2) == "⟦Paused 2 monitors.⟧"
    finally:
        i18n.deactivate(token)
    assert i18n._("Saved.") == "Saved." and i18n.word("up") == "up"
    assert i18n.ngettext("Paused %(num)s monitor.", "Paused %(num)s monitors.", 1) == "Paused 1 monitor."


def test_the_pseudo_catalog_reads_back(pseudo):
    """write_mo above writes what the standard library reads (so the main check really uses the catalog)."""
    with open(pseudo / PSEUDO / "LC_MESSAGES" / "meshhound.mo", "rb") as f:
        t = gettext.GNUTranslations(f)
    assert (
        t.gettext("Settings") == "⟦Settings⟧" and t.ngettext("%(count)s hop", "%(count)s hops", 3) == "⟦%(count)s hops⟧"
    )


# --- the template file and the committed catalogs ---------------------------------------------------------------------


def test_the_committed_pot_is_up_to_date(tmp_path, monkeypatch):
    """meshhound/locale/meshhound.pot has exactly the strings the code has now (run scripts/update-translations.sh)."""
    frontend = pytest.importorskip("babel.messages.frontend")
    out = tmp_path / "now.pot"
    monkeypatch.chdir(REPO)
    frontend.CommandLineInterface().run(
        ["pybabel", "-q", "extract", "-F", "babel.cfg", "-k", "N_", "--no-wrap", "--sort-output",
         "--add-location=file", "--omit-header", "-o", str(out), "meshhound"]
    )  # fmt: skip
    assert read_pot(POT) == read_pot(out), "meshhound.pot is out of date: run scripts/update-translations.sh"


def test_committed_catalogs_are_compiled():
    """Every .po has its .mo next to it, compiled from the same text (installs read the .mo as they are)."""
    babel = pytest.importorskip("babel.messages.pofile")
    for po in sorted((REPO / "meshhound" / "locale").glob("*/LC_MESSAGES/meshhound.po")):
        mo = po.with_suffix(".mo")
        assert mo.exists(), f"{mo} is missing: run scripts/update-translations.sh"
        with open(po, "rb") as f:
            cat = babel.read_po(f)
        with open(mo, "rb") as f:
            t = gettext.GNUTranslations(f)
        for m in cat:
            if m.id and m.string and not m.fuzzy and isinstance(m.id, str):
                assert t.gettext(m.id) == m.string, (po, m.id)


def test_strings_marked_in_python_are_extracted():
    """N_() constants that the pages translate where they show them (states, days, kinds) are in the .pot."""
    from meshhound.configio import TARGET_KINDS
    from meshhound.maintenance import DAY_NAMES

    ids = {m for m, _ in read_pot(POT)}
    assert set(i18n.WORDS.values()) | set(DAY_NAMES) | set(TARGET_KINDS.values()) <= ids
