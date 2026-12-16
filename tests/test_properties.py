"""Property-based tests: mesh text limits, the monitor state machine, form cleaning and the Uptime Kuma import.

Hypothesis runs derandomized (examples derived from each test's name) with no example database, so every run, local
or CI, checks exactly the same inputs and a failure seen once is seen every time. Known bugs are pinned by plain
regression tests marked ``xfail(strict=True)``; the properties are narrowed just enough to pass around them.
"""

import asyncio
import json
import math
import os
import tempfile
import time

import pytest
from hypothesis import HealthCheck, Phase, example, given, note, settings
from hypothesis import strategies as st

from meshhound.core import Change, Hub, _name_list, fit_bytes, mesh_text
from meshhound.db import DB
from meshhound.kuma import import_backup
from meshhound.monitors import TYPES, Result, clean_config

# MESHHOUND_EXPLORE=1 draws fresh random inputs, ten times as many; the default is the fixed CI set.
EXPLORE = os.environ.get("MESHHOUND_EXPLORE") == "1"
PROPS = settings(
    derandomize=not EXPLORE,
    database=None,
    deadline=None,
    max_examples=2000 if EXPLORE else 200,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
SLOW = settings(PROPS, max_examples=100)  # each example opens a fresh SQLite file

# ----------------------------------------------------------------------------- mesh text
TRICKY = [
    "NAS",
    "nas.local",
    "192.168.1.10",
    "👨‍👩‍👧‍👦 family",  # zero-width joiner sequence
    "🇩🇪🇺🇸🇯🇵",  # regional-indicator pairs
    "é̂̃̄",  # stacked combining marks
    "日本語サーバー",
    "서버실 스위치",
    "Привет-мир",
    "a‍b‌c﻿d",
    "‍" * 40,
    "x" * 300,
    "🐕" * 80,
    "mixed é🐕日 name with spaces " * 5,
    "",
]
any_char = st.characters(exclude_categories=("Cs",))
names = st.one_of(
    st.sampled_from(TRICKY),
    st.text(any_char, max_size=40),
    st.text(st.sampled_from("aé日🐕́‍ "), max_size=30),
    st.text("abcdefghij", min_size=1, max_size=8),
)
prefixes = st.one_of(
    st.sampled_from(["MH", "", "Hound", "🐕", "Ω"]),
    st.text(st.characters(exclude_categories=("Cc", "Cs", "Zs", "Zl", "Zp")), max_size=3).filter(
        lambda p: len(p.encode()) <= 6
    ),
)
limits = st.integers(20, 200)


@st.composite
def changes(draw, max_size=200):
    out = []
    for i, (name, new, deps) in enumerate(
        draw(st.lists(st.tuples(names, st.sampled_from(["down", "up"]), st.integers(0, 12)), max_size=max_size))
    ):
        old = "up" if new == "down" else "down"
        out.append(Change(i, name, old, new, "timeout", "normal", False, dependents=deps if new == "down" else 0))
    return out


def _labels(cs: list[Change]) -> tuple[list[str], list[str]]:
    downs = [c.name + (f"+{c.dependents}" if c.dependents else "") for c in cs if c.new == "down"]
    return downs, [c.name for c in cs if c.new == "up"]


def _nbytes(s: str) -> int:
    return len(s.encode())


def _check_utf8(s: str, source: str) -> None:
    raw = s.encode("utf-8")  # raises on lone surrogates
    assert raw.decode("utf-8") == s
    assert "�" not in s or "�" in source  # nothing was replaced on the way


@PROPS
@given(st.text(any_char, max_size=300), st.integers(0, 250))
@example("é" * 100, 21)
@example("🐕🐕", 7)
@example("ab   cd", 5)
def test_fit_bytes_within_limit_and_a_prefix(text, limit):
    out = fit_bytes(text, limit)
    _check_utf8(out, text)
    assert _nbytes(out) <= limit
    if _nbytes(text) <= limit:
        assert out == text
    else:
        body = out.removesuffix("…") if not text.startswith(out) else out
        assert text.startswith(body)


@PROPS
@given(st.lists(names, max_size=30), st.integers(6, 200))
@example(["Server"] * 10, 6)
def test_name_list_fits_its_room(ns, room):
    # Guaranteed while the room holds " (+N)" (6 bytes) and N has one digit; see the xfail tests below.
    if len(ns) > 10:
        ns = ns[:10]
    out = _name_list(ns, room)
    _check_utf8(out, "".join(ns))
    assert _nbytes(out) <= room
    full = ", ".join(ns)
    if all(ns) and _nbytes(full) + 5 + len(str(len(ns))) <= room:
        assert out == full  # with a little slack, nothing is dropped


@PROPS
@given(changes(), prefixes, limits)
@example([], "MH", 20)
@example([Change(1, "x" * 300, "up", "down", "", "normal", False)], "MH", 20)
def test_mesh_text_hard_limit_and_order(cs, prefix, limit):
    out = mesh_text(cs, prefix, limit)
    note(repr(out))
    _check_utf8(out, prefix + "".join(c.name for c in cs))
    assert _nbytes(out) <= limit  # hard product guarantee
    downs = _labels(cs)[0]
    head = f"{prefix} " if prefix else ""
    assert out.startswith(head + ("DOWN:" if downs else "UP:"))  # prefix kept, DOWN listed before UP


@PROPS
@given(changes(max_size=10), prefixes, st.integers(60, 200))
def test_mesh_text_keeps_both_sections(cs, prefix, limit):
    downs, ups = _labels(cs)
    out = mesh_text(cs, prefix, limit)
    if downs and ups:
        assert " | UP: " in out
        assert out.index("DOWN:") < out.index(" | UP: ")


@PROPS
@given(changes(max_size=12), prefixes, limits)
def test_mesh_text_drops_nothing_when_it_fits(cs, prefix, limit):
    downs, ups = _labels(cs)
    head = f"{prefix} " if prefix else ""
    budget = limit - _nbytes(head)

    def slack(xs: list[str]) -> int:
        return 5 + len(str(len(xs)))

    d, u = ", ".join(downs), ", ".join(ups)
    if downs and ups:
        plain = f"{head}DOWN: {d} | UP: {u}"
        fits = _nbytes(u) + slack(ups) <= budget // 3 - 4 and _nbytes(plain) + slack(downs) <= limit
    elif downs:
        plain = f"{head}DOWN: {d}"
        fits = _nbytes(plain) + slack(downs) <= limit
    else:
        plain = f"{head}UP: {u}"
        fits = _nbytes(plain) + slack(ups) <= limit
    if fits and all(c.name for c in cs):  # an empty first name loses its ", " (harmless)
        assert mesh_text(cs, prefix, limit) == plain


@pytest.mark.parametrize("count", [0, 1, 2, 11, 200])
@pytest.mark.parametrize("name", TRICKY, ids=range(len(TRICKY)))
@pytest.mark.parametrize("mix", ["down", "up", "both"])
def test_mesh_text_extremes(count, name, mix):
    news = {"down": ["down"], "up": ["up"], "both": ["down", "up"]}[mix]
    cs = [
        Change(i, f"{name}{i}", "x", news[i % len(news)], "", "normal", False, dependents=i % 3) for i in range(count)
    ]
    for prefix in ("MH", "🐕", ""):
        for limit in (20, 21, 22, 23, 24, 50, 130, 200):
            out = mesh_text(cs, prefix, limit)
            _check_utf8(out, name)
            assert _nbytes(out) <= limit
            assert out.startswith(prefix)


# Known formatting bugs. None breaks the mesh byte limit (mesh_text trims its final text), but each loses names.
@pytest.mark.xfail(strict=True, reason="_name_list returns more than `room` bytes when the first name doesn't fit")
def test_name_list_overflows_room():
    assert _nbytes(_name_list(["Server", "NAS"], 4)) <= 4


@pytest.mark.xfail(strict=True, reason="_name_list drops names that fit when ' (+N)' would not have")
def test_name_list_drops_names_that_fit():
    assert _name_list(["a", "b"], 4) == "a, b"


@pytest.mark.xfail(strict=True, reason="mesh_text caps UP names at a third of the budget even when all fits")
def test_mesh_text_truncates_up_names_that_fit():
    cs = [
        Change(1, "NAS", "up", "down", "timeout", "normal", False),
        Change(2, "Backup-Server-Offsite-Primary", "down", "up", "", "normal", False),
    ]
    assert mesh_text(cs, "MH", 60) == "MH DOWN: NAS | UP: Backup-Server-Offsite-Primary"


# ----------------------------------------------------------------------------- state machine
class _StubRadio:
    connected = True

    async def send_channel(self, idx, text):
        return True, "sent"

    async def send_dm(self, key, text):
        return True, "acked"

    def contacts(self):
        return {}

    async def stop(self):
        pass


class _Model:
    """Reference: status is a function of the results so far, not of the previous status."""

    def __init__(self):
        self.any_ok = False
        self.streak = 0  # consecutive failures
        self.went_down = False  # this failure streak has exceeded the retries at some step
        self.status = "pending"
        self.open_incident = False
        self.incidents = 0
        self.pending: list[tuple[str, str]] = []

    def step(self, ok: bool, retries: int) -> tuple[bool, tuple[str, str] | None]:
        if ok:
            self.any_ok, self.streak, self.went_down = True, 0, False
        else:
            self.streak += 1
            self.went_down = self.went_down or self.streak > retries
        old = self.status
        if ok:
            self.status = "up"
        elif self.went_down:
            self.status = "down"
        else:
            self.status = "up" if self.any_ok else "pending"
        change = (old, self.status) if old != self.status and self.status in ("up", "down") else None
        if change and self.status == "down":
            assert not self.open_incident
            self.open_incident, self.incidents = True, self.incidents + 1
        elif change:
            self.open_incident = False
        if change and change != ("pending", "up"):
            self.pending.append(change)
        return (not ok and self.status != "down"), change

    def flush(self) -> list[str]:
        window, self.pending = self.pending, []
        if not window:
            return []
        first_old, last_new = window[0][0], window[-1][1]
        if first_old == last_new or (first_old == "pending" and last_new == "up"):
            return []
        return [f"MH {'DOWN' if last_new == 'down' else 'UP'}: Router"]


async def _run_machine(steps: list[tuple[bool, int, bool]]) -> None:
    with tempfile.TemporaryDirectory() as d:
        db = DB(os.path.join(d, "p.db"))
        await db.open()
        hub = Hub(db, d)
        hub.radio = _StubRadio()
        try:
            await db.set_setting("batch_seconds", 3600)  # flushed by hand below
            mid = await db.execute(
                "INSERT INTO monitors(name, type, config, interval, retries, timeout, criticality, created) "
                "VALUES('Router', 'tcp', '{}', 60, 0, 5, 'normal', ?)",
                (time.time(),),
            )
            await db.execute(
                "INSERT INTO targets(name, kind, config, min_criticality, mode, created) "
                "VALUES('mesh', 'mesh_channel', '{\"channel_idx\": 1}', 'normal', 'always', ?)",
                (time.time(),),
            )
            base = await db.one("SELECT * FROM monitors WHERE id=?", (mid,))
            model = _Model()
            sent: list[str] = []
            for n, (ok, retries, flush) in enumerate(steps):
                res = Result(True, 1.0, "ok") if ok else Result(False, None, "timeout")
                retrying = await hub.record(dict(base, retries=retries), res)
                want_retrying, _ = model.step(ok, retries)
                where = f"step {n}: {steps[: n + 1]}"
                st_ = await db.one("SELECT status, fails FROM monitor_state WHERE monitor_id=?", (mid,))
                assert (st_["status"], st_["fails"]) == (model.status, model.streak), where
                assert retrying == want_retrying, where
                assert [(c.old, c.new) for c in hub._pending] == model.pending, where
                incs = await db.all("SELECT * FROM incidents WHERE monitor_id=? ORDER BY id", (mid,))
                open_ = [i for i in incs if i["ended"] is None]
                assert len(incs) == model.incidents and len(open_) == int(model.open_incident), where
                assert all(i["ended"] >= i["started"] for i in incs if i["ended"] is not None), where
                assert not open_ or open_[0]["id"] == incs[-1]["id"], where  # only the newest can be open
                if flush:
                    await hub.flush_alerts()
                    sent += model.flush()
                    bodies = [r["body"] for r in await db.all("SELECT body FROM outbox ORDER BY id")]
                    assert bodies == sent, where
        finally:
            if hub._flush_task:
                hub._flush_task.cancel()
                await asyncio.gather(hub._flush_task, return_exceptions=True)
            await db.close()


@st.composite
def machine_runs(draw):
    fixed = draw(st.none() | st.integers(0, 4))
    retries = st.just(fixed) if fixed is not None else st.integers(0, 4)
    return draw(st.lists(st.tuples(st.booleans(), retries, st.integers(0, 3).map(lambda x: x == 0)), max_size=30))


@SLOW
@given(machine_runs())
@example([(True, 2, True), (False, 2, False), (False, 2, False), (False, 2, True), (True, 2, True)])
@example([(False, 0, False), (True, 0, False), (False, 0, False), (True, 0, True)])  # flap inside one batch
@example([(False, 3, False), (False, 0, False), (False, 3, False), (True, 3, True)])  # retries lowered mid-streak
def test_state_machine_matches_model(steps):
    asyncio.run(_run_machine(steps))


# ----------------------------------------------------------------------------- clean_config
json_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.sampled_from([10**30, -(10**30), 2**63]),
    st.floats(),
    st.text(any_char, max_size=50),
    st.builds(lambda c, n: c * n, st.sampled_from("9a 🐕日‍"), st.integers(0, 20_000)),
)
junk = st.recursive(
    json_scalars,
    lambda kids: st.lists(kids, max_size=4) | st.dictionaries(st.text(max_size=8), kids, max_size=4),
    max_leaves=12,
)
FIELD_NAMES = sorted({f.name for t in TYPES.values() for f in t["fields"]})


@PROPS
@given(
    st.sampled_from(sorted(TYPES)),
    st.dictionaries(
        st.sampled_from(FIELD_NAMES) | st.text(max_size=10),
        junk | st.sampled_from(["", " ", "0", "443", " 22 ", "٣", "1_000", "9" * 5000, 10**4400, "GET", "AAAA"]),
    ),
)
def test_clean_config_returns_config_or_value_error(mtype, form):
    try:
        out = clean_config(mtype, form)
    except ValueError:
        return
    fields = TYPES[mtype]["fields"]
    assert set(out) == {f.name for f in fields}
    for f in fields:
        v = out[f.name]
        if f.kind == "bool":
            assert isinstance(v, bool)
        elif f.kind == "int":
            assert v is None or isinstance(v, int)
        elif f.kind == "select":
            assert v in f.options
        else:
            assert isinstance(v, str) and (v.strip() or not f.required)


# ----------------------------------------------------------------------------- Kuma import
def _kuma_monitors() -> list[dict]:
    common = {
        "interval": 60,
        "retryInterval": 60,
        "maxretries": 1,
        "timeout": 48,
        "active": True,
        "description": None,
        "weight": 2000,
        "parent": None,
        "notificationIDList": {},
        "tags": [{"tag_id": 1, "name": "lan", "color": "#2563eb", "value": ""}],
    }
    return [
        {
            **common,
            "id": 1,
            "name": "Website",
            "type": "http",
            "url": "https://example.com",
            "method": "GET",
            "accepted_statuscodes": ["200-299"],
            "ignoreTls": False,
            "expiryNotification": True,
        },
        {
            **common,
            "id": 2,
            "name": "Status page",
            "type": "keyword",
            "url": "https://example.com/status",
            "keyword": "All good",
            "invertKeyword": False,
            "accepted_statuscodes": '["200-299"]',
        },
        {**common, "id": 3, "name": "NAS SMB", "type": "port", "hostname": "nas.local", "port": 445},
        {**common, "id": 4, "name": "Gateway", "type": "ping", "hostname": "192.168.1.1", "active": 0},
        {
            **common,
            "id": 5,
            "name": "DNS",
            "type": "dns",
            "hostname": "example.com",
            "dns_resolve_type": "A",
            "dns_resolve_server": "192.168.1.1",
        },
        {**common, "id": 6, "name": "Backup job", "type": "push", "pushToken": "abc123", "tags": []},
        {**common, "id": 7, "name": "Containers", "type": "docker", "docker_container": "web"},
        {**common, "id": 8, "name": "Home", "type": "group"},
        {**common, "id": 9, "name": "API", "type": "json-query", "url": "https://example.com/api"},
    ]


STR_KEYS = ("name", "description", "keyword", "method", "dns_resolve_server", "pushToken")
REQUIRED_KEYS = ("url", "hostname")
NUM_KEYS = ("interval", "maxretries", "timeout", "port", "retryInterval", "weight")
ANY_KEYS = ("active", "ignoreTls", "invertKeyword", "expiryNotification", "notificationIDList", "parent", "extra")
big_text = st.builds(lambda c, n: c * n, st.sampled_from("x é🐕日‍"), st.integers(0, 100_000))
text = st.text(any_char, max_size=40) | big_text
typed_num = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-(2**63), 2**63 - 1),
    st.floats(-1e18, 1e18, allow_nan=False),
    st.integers(-(10**6), 10**6).map(str),
    st.text("xyz -", max_size=5),  # not a number: a ValueError is fine
)
tag = st.fixed_dictionaries({"name": st.none() | text}, optional={"color": text, "value": st.none() | text})
tags = st.none() | st.lists(tag | json_scalars, max_size=4)
codes = st.none() | st.lists(text, max_size=3) | st.lists(text, max_size=3).map(json.dumps)


def _wrap(monitors: list, how: int):
    if how == 0:
        return {"version": "1.23.16", "notificationList": [], "monitorList": monitors}
    if how == 1:
        return {"monitors": monitors}
    if how == 2:
        return {"monitors": {str(i): m for i, m in enumerate(monitors)}}
    return monitors


def _unsupported(t: str) -> bool:
    return t not in ("http", "keyword", "port", "ping", "dns", "push")


@st.composite
def typed_exports(draw):
    """Realistic exports whose values keep a plausible type: what the importer is meant to cope with today."""
    out = []
    for m in draw(st.permutations(_kuma_monitors())):
        if draw(st.integers(0, 9)) == 0:
            out.append(draw(json_scalars))  # not a monitor at all
            continue
        m = dict(m)
        for k in STR_KEYS:
            op = draw(st.integers(0, 5))
            if op == 0:
                m.pop(k, None)
            elif op == 1:
                m[k] = None
            elif op == 2:
                m[k] = draw(text)
        for k in REQUIRED_KEYS:
            if k in m and draw(st.booleans()):
                m[k] = draw(text.filter(lambda s: s.strip()))
        for k in NUM_KEYS:
            op = draw(st.integers(0, 3))
            if op == 0:
                m.pop(k, None)
            elif op == 1:
                m[k] = draw(typed_num)
        for k in ANY_KEYS:
            if draw(st.integers(0, 3)) == 0:
                m[k] = draw(junk)
        if draw(st.integers(0, 3)) == 0:
            m["type"] = draw(st.sampled_from(["mqtt", "real-browser", "group", "", None]) | text.filter(_unsupported))
        if m.get("type") == "dns" and draw(st.booleans()):
            m["dns_resolve_type"] = draw(st.sampled_from(["A", "AAAA", "CNAME", "MX", "TXT", "NS", None]))
        if "accepted_statuscodes" in m and draw(st.booleans()):
            m["accepted_statuscodes"] = draw(codes)
        if draw(st.booleans()):
            m["tags"] = draw(tags)
        out.append(m)
    return _wrap(out, draw(st.integers(0, 3)))


@st.composite
def wild_exports(draw):
    """Anything goes: any key dropped or set to any JSON value."""
    out = []
    for m in draw(st.permutations(_kuma_monitors())):
        m = dict(m)
        for k in [*m, "extra"]:
            op = draw(st.integers(0, 4))
            if op == 0:
                m.pop(k, None)
            elif op == 1:
                m[k] = draw(junk)
        out.append(m)
    return _wrap(out, draw(st.integers(0, 3)))


async def _import(export, strict: bool) -> None:
    raw = export if isinstance(export, str) else json.dumps(export)
    with tempfile.TemporaryDirectory() as d:
        db = DB(os.path.join(d, "k.db"))
        await db.open()
        try:
            try:
                res = await import_backup(db, raw)
            except ValueError:
                if strict:  # a refused file changes nothing
                    assert await db.all("SELECT id FROM monitors") == []
                return
            rows = await db.all("SELECT * FROM monitors")
            assert sorted(res["added"]) == sorted(r["name"] for r in rows)
            for r in rows:
                assert r["type"] in TYPES
                clean_config(r["type"], json.loads(r["config"]))  # raises ValueError if the stored config is bad
                if strict:  # the same bounds as the monitor form
                    assert r["name"].strip()
                    assert 20 <= r["interval"] <= 86400 and 0 <= r["retries"] <= 20
                    assert math.isfinite(r["timeout"]) and 1 <= r["timeout"] <= 120
        finally:
            await db.close()


@SLOW
@given(typed_exports())
def test_kuma_import_survives_typed_junk(export):
    asyncio.run(_import(export, strict=False))


def test_kuma_import_unmutated_export():
    asyncio.run(_import({"version": "1.23.16", "monitorList": _kuma_monitors()}, strict=True))


@pytest.mark.parametrize("raw", ["not json", "42", '"text"', "null", "{}", '{"monitorList": 5}', "[]", "[1, null]"])
def test_kuma_import_rejects_or_ignores_non_exports(raw):
    asyncio.run(_import(raw, strict=True))


def _ping(**kw) -> dict:
    return {"monitorList": [{"name": "Gateway", "type": "ping", "hostname": "192.168.1.1", **kw}]}


KUMA_BUGS = {
    "name-not-string": _ping(name=5),
    "method-not-string": {"monitorList": [{"name": "W", "type": "http", "url": "https://example.com", "method": 1}]},
    "numeric-status-codes": {
        "monitorList": [{"name": "W", "type": "http", "url": "https://example.com", "accepted_statuscodes": [200]}]
    },
    "status-codes-json-number": {
        "monitorList": [{"name": "W", "type": "http", "url": "https://example.com", "accepted_statuscodes": "200"}]
    },
    "port-list": {"monitorList": [{"name": "SSH", "type": "port", "hostname": "nas.local", "port": [22]}]},
    "tag-name-list": _ping(tags=[{"name": ["lan"]}]),
    "interval-infinity": '{"monitorList": [{"name": "G", "type": "ping", "hostname": "192.168.1.1", "interval": 1e400}]}',
    "interval-too-big-for-sqlite": _ping(interval=10**30),
    "retries-too-big-for-sqlite": _ping(maxretries=10**30),
    "timeout-nan": _ping(timeout="nan"),
    "deeply-nested-json": "[" * 100_000,
    "missing-hostname-stored": {"monitorList": [{"name": "Gateway", "type": "ping"}]},
    "unsupported-dns-record-stored": {
        "monitorList": [{"name": "D", "type": "dns", "hostname": "example.com", "dns_resolve_type": "SRV"}]
    },
}


@pytest.mark.xfail(strict=True, reason="Kuma import crashes or stores monitors the form would refuse")
@pytest.mark.parametrize("export", list(KUMA_BUGS.values()), ids=list(KUMA_BUGS))
def test_kuma_import_known_bugs(export):
    asyncio.run(_import(export, strict=False))


@pytest.mark.xfail(strict=True, reason="Kuma import: see test_kuma_import_known_bugs; also no bounds on numbers")
@pytest.mark.filterwarnings("ignore::hypothesis.errors.HypothesisWarning")  # large failing example
@settings(PROPS, max_examples=100, phases=[Phase.explicit, Phase.generate])  # stops at the first failure
@given(wild_exports())
def test_kuma_import_survives_any_junk(export):
    asyncio.run(_import(export, strict=True))
