"""V2 N1: routes. The route table and its settings, the per-request choice in scout.net.http_client, the verdicts
and their time limit, the start checks, the browser's route, and the task record and CLI (the routes fixed per task;
an old record's Tor choice loads as routes). Offline: every route's transport is a MockTransport labelled with its
route, and the Tor tunnel is faked (nothing leaves this machine)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

import scout.agent
import scout.cli
import scout.net as net
from scout import routes
from scout.browser.config import parse_browser_config
from scout.task import TaskRecord

from conftest import VPN_OFFLINE
from test_phase1 import FakeLLM, call, mock_client

FAKE_TOR = "socks5://127.0.0.1:1"              # never connected to: the transports below are mocks


@pytest.fixture
def wire(monkeypatch):
    """Every route's transport answers itself, saying which route it is; `seen` lists (route, host) per request.
    `fail[(route, host)]` makes that route fail for that host: an exception or a status."""
    seen: list[tuple[str, str]] = []
    fail: dict[tuple[str, str], object] = {}
    opened: list[str] = []

    @contextmanager
    def fake_tor():
        opened.append("tor")
        yield FAKE_TOR
    monkeypatch.setattr(net, "tor_proxy_url", fake_tor)

    def inner(proxy):
        route = "tor" if proxy == FAKE_TOR else "direct" if proxy is None else f"other:{proxy}"

        def handler(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            seen.append((route, host))
            what = fail.get((route, host))
            if isinstance(what, Exception):
                raise what
            if isinstance(what, int):
                return httpx.Response(what, text=f"{route} exits are blocked")
            return httpx.Response(200, json={"route": route})
        return httpx.MockTransport(handler)
    monkeypatch.setattr(net, "_inner", inner)
    return SimpleNamespace(seen=seen, fail=fail, opened=opened)


FAST = dict(policy=net.RetryPolicy(attempts=1, base=0, sleep=lambda s: None))


# -- the table and the settings ---------------------------------------------------------------------------------------

def test_the_route_table_is_well_formed():
    assert list(routes.ROUTES) == ["tor", "vpn", "direct"]
    for r in routes.ROUTES.values():
        assert r.meaning and r.leaves and r.check_doc and callable(r.open) and callable(r.check)
    assert all(r.built and r.browser for r in routes.ROUTES.values())          # V2 N2 built the vpn route
    assert routes.ROUTES["vpn"].check() == VPN_OFFLINE                            # offline: no VM (tests/conftest.py)
    assert routes.ROUTES["direct"].check() is None
    assert {k: v for k, v in routes.SHORT_FORMS.items()} == {"on": ("tor",), "off": ("direct",),
                                                             "prefer": ("tor", "direct")}


@pytest.mark.parametrize("text, want", [
    ("on", ["tor"]), ("off", ["direct"]), ("prefer", ["tor", "direct"]), ("ask", None), ("ASK", None),
    ("tor,direct", ["tor", "direct"]), ("direct, tor", ["direct", "tor"]), ("vpn,direct", ["vpn", "direct"]),
    ("tor", ["tor"]),
])
def test_route_lists_and_short_forms_are_read(text, want):
    assert routes.parse(text) == want


@pytest.mark.parametrize("text, says", [("", "empty"), ("tor,tor", "twice"), ("tor,proxy", "unknown route"),
                                        (",", "empty")])
def test_a_bad_route_list_is_refused_with_the_fix(text, says):
    with pytest.raises(routes.RouteError, match=says) as e:
        routes.parse(text, source="SCOUT_ROUTES")
    assert "SCOUT_ROUTES" in str(e.value) and "Fix" in str(e.value)


def test_scout_routes_wins_and_scout_tor_is_its_short_form(monkeypatch):
    monkeypatch.delenv("SCOUT_ROUTES", raising=False)
    monkeypatch.delenv("SCOUT_TOR", raising=False)
    assert routes.setting("prefer") == ["tor", "direct"] and routes.setting("ask") is None
    assert routes.setting("on") == ["tor"] and routes.setting("off") == ["direct"]
    monkeypatch.setenv("SCOUT_ROUTES", "direct,tor")
    assert routes.setting("ask") == ["direct", "tor"]
    monkeypatch.setenv("SCOUT_TOR", "on")                     # both set, and they disagree: refused, both named
    with pytest.raises(routes.RouteError, match="SCOUT_ROUTES=direct,tor and SCOUT_TOR=on"):
        routes.setting("on")
    monkeypatch.setenv("SCOUT_TOR", "ask")
    assert routes.setting("ask") == ["direct", "tor"]


def test_prefer_is_a_tor_mode_of_the_browser_config():
    cfg = parse_browser_config({"hosts": {"h": {"kind": "local"}},
                                "profiles": {"p": {"host": "h", "port": 1}, "t": {"host": "h", "port": 2}},
                                "search": {"profile": "p", "tor_profile": "t", "tor": "prefer"}})
    assert cfg.search.tor == "prefer" and cfg.search.vpn_profile is None


def test_flags_are_one_list():
    assert routes.from_flags(None, None) is None
    assert routes.from_flags(None, True) == ["tor"] and routes.from_flags(None, False) == ["direct"]
    assert routes.from_flags("prefer", None) == ["tor", "direct"]
    assert routes.from_flags("tor", True) == ["tor"]
    with pytest.raises(routes.RouteError, match="disagree"):
        routes.from_flags("tor,direct", True)
    with pytest.raises(routes.RouteError):
        routes.from_flags("ask", None)
    assert routes.shown(["tor"]) == "Tor on" and routes.shown(["direct"]) == "Tor off"
    assert routes.shown(["tor", "direct"]) == "routes tor, direct" and routes.flag(["vpn"]) == "--routes vpn"


# -- requests: the per-request choice -----------------------------------------------------------------------------------

def test_a_route_off_the_list_is_never_used_for_requests(wire):
    with net.http_client(["direct"], **FAST) as c:
        assert c.get("https://a.example/x").json() == {"route": "direct"}
    with net.http_client(["tor"], **FAST) as c:
        assert c.get("https://a.example/x").json() == {"route": "tor"}
    assert wire.seen == [("direct", "a.example"), ("tor", "a.example")] and wire.opened == ["tor"]
    wire.seen.clear()
    wire.fail[("direct", "b.example")] = 403               # refused directly, and Tor is not listed: never tried
    with net.http_client(["direct"], **FAST) as c:
        assert c.get("https://b.example/").status_code == 403
    assert wire.seen == [("direct", "b.example")]


def test_tor_alone_never_goes_direct(wire, monkeypatch):
    monkeypatch.setattr(routes, "socks_greets", lambda url: "proxy gone")
    for failure in (httpx.ConnectError("refused"), 403, 429, httpx.ReadTimeout("slow")):
        wire.seen.clear()
        wire.fail[("tor", "c.example")] = failure
        with net.http_client(["tor"], **FAST) as c:
            if isinstance(failure, int):
                assert c.get("https://c.example/").status_code == failure
            else:
                with pytest.raises(net.TorUnavailable if isinstance(failure, httpx.ConnectError) else httpx.TransportError):
                    c.get("https://c.example/")
        assert wire.seen and all(route == "tor" for route, _ in wire.seen)
    # the old bool, keyword or positional, is tor alone too
    with net.http_client(tor=True, **FAST) as c:
        c.get("https://d.example/")
    with net.http_client(True, **FAST) as c:
        c.get("https://d.example/")
    assert wire.seen[-2:] == [("tor", "d.example"), ("tor", "d.example")]

    @contextmanager
    def no_tunnel():                                       # the tunnel does not open: TorUnavailable, nothing direct
        raise net.TorUnavailable("ssh tunnel to the Tor host did not open in time")
        yield
    monkeypatch.setattr(net, "tor_proxy_url", no_tunnel)
    wire.seen.clear()
    with pytest.raises(net.TorUnavailable, match="did not open"):
        with net.http_client(["tor"], **FAST):
            pass
    assert wire.seen == []


def test_a_bad_verdict_moves_the_host_to_the_next_listed_route(wire):
    v = routes.Verdicts()
    wire.fail[("tor", "blocks-tor.example")] = 403
    with net.http_client(["tor", "direct"], verdicts=v, **FAST) as c:
        assert c.get("https://blocks-tor.example/a").json() == {"route": "direct"}   # moved within the call
        assert c.get("https://blocks-tor.example/b").json() == {"route": "direct"}   # and stays moved
        assert c.get("https://fine.example/").json() == {"route": "tor"}             # another host: the first route
    assert wire.seen == [("tor", "blocks-tor.example"), ("direct", "blocks-tor.example"),
                         ("direct", "blocks-tor.example"), ("tor", "fine.example")]
    bad = v.verdict("blocks-tor.example", "tor")
    assert bad["ok"] is False and bad["evidence"] == "HTTP 403" and bad["until"] > bad["at"]
    assert v.verdict("blocks-tor.example", "direct")["ok"] is True
    wire.fail[("direct", "down.example")] = httpx.ConnectError("no route")   # a connection failure moves it too
    with net.http_client(["direct", "tor"], verdicts=v, **FAST) as c:
        assert c.get("https://down.example/").json() == {"route": "tor"}
    assert v.bad("down.example", "direct")


def test_only_safe_requests_go_again_on_the_next_route(wire):
    wire.fail[("tor", "form.example")] = 403
    with net.http_client(["tor", "direct"], **FAST) as c:
        assert c.post("https://form.example/", content=b"x").status_code == 403    # not sent twice
        assert c.get("https://form.example/").json() == {"route": "direct"}        # the next call moves
    assert wire.seen == [("tor", "form.example"), ("direct", "form.example")]


def test_a_route_that_cannot_be_opened_is_skipped_only_when_others_are_listed(wire, monkeypatch):
    @contextmanager
    def no_tunnel():
        raise net.TorUnavailable("tor is down")
        yield
    monkeypatch.setattr(net, "tor_proxy_url", no_tunnel)
    v = routes.Verdicts()
    with net.http_client(["tor", "direct"], verdicts=v, **FAST) as c:
        assert c.get("https://e.example/").json() == {"route": "direct"}
    assert v.unavailable("tor")["evidence"] == "tor is down"
    with pytest.raises(routes.VpnUnavailable, match="offline tests"):          # vpn alone, and it cannot open
        with net.http_client(["vpn"], **FAST):
            pass
    with net.http_client(["vpn", "direct"], **FAST) as c:
        assert c.get("https://e.example/").json() == {"route": "direct"}
    with pytest.raises(routes.RouteError):
        with net.http_client(None):                        # never a silent default
            pass


def test_verdicts_expire():
    now = [1000.0]
    v = routes.Verdicts(clock=lambda: now[0])
    v.record("x.example", "tor", False, "HTTP 403")
    v.record("y.example", "tor", True, "HTTP 200")
    assert v.bad("x.example", "tor") and v.order(["tor", "direct"], "x.example") == ["direct", "tor"]
    now[0] += routes.FAILED_SECONDS + 1                     # the failed verdict no longer holds: tor is first again
    assert not v.bad("x.example", "tor") and v.order(["tor", "direct"], "x.example") == ["tor", "direct"]
    assert v.verdict("y.example", "tor")["ok"] is True
    now[0] += routes.WORKED_SECONDS
    assert v.verdict("y.example", "tor") is None and v.current() == []
    v.record(routes.ANY_HOST, "tor", False, "check failed")    # a route-wide verdict holds for every host
    assert v.bad("z.example", "tor") and v.unavailable("tor")
    v.record("z.example", "tor", True, "HTTP 200")             # the host's own verdict comes first
    assert not v.bad("z.example", "tor")


def test_the_verdict_table_stays_small_and_is_replaced_not_changed():
    rows: list[dict] = []
    v = routes.Verdicts(rows)
    first = v.record("a.example", "tor", True, "HTTP 200")
    v.record("a.example", "tor", False, "HTTP 403")
    assert len(rows) == 1 and first["ok"] is True and rows[0]["ok"] is False       # replaced, the old dict intact
    for i in range(routes.MAX_VERDICTS + 20):
        v.record(f"h{i}.example", "direct", True, "x" * 500)
    assert len(rows) == routes.MAX_VERDICTS and len(rows[-1]["evidence"]) == routes.EVIDENCE_CHARS


# -- the start checks and the browser -------------------------------------------------------------------------------

def record(routes_: list[str] | None, **state) -> TaskRecord:
    rec = TaskRecord.create("Find papers on hydrogen.", routes=routes_)
    rec.state.update(state)
    return rec


def test_the_start_check_records_each_route_and_picks_the_browser_route(monkeypatch):
    monkeypatch.setitem(routes.ROUTES, "tor", replace(routes.ROUTES["tor"], check=lambda: "tor answered nothing"))
    rec = record(["tor", "direct"])
    problems = routes.real_start_check(rec)
    assert problems == {"tor": "tor answered nothing", "direct": None}
    assert rec.state["browser_route"] == "direct" and rec.tor is False
    assert routes.verdicts_of(rec).unavailable("tor") and not routes.verdicts_of(rec).unavailable("direct")
    alone = record(["tor"])
    with pytest.raises(net.TorUnavailable, match="tor answered nothing"):
        routes.real_start_check(alone)
    with pytest.raises(routes.VpnUnavailable, match="offline tests") as e:
        routes.real_start_check(record(["vpn"]))
    assert not isinstance(e.value, net.TorUnavailable)


def test_the_tor_check_is_the_socks_greeting_through_the_tunnel(monkeypatch):
    import socket
    import threading
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def answer():
        conn, _ = srv.accept()
        with conn:
            assert conn.recv(3) == b"\x05\x01\x00"
            conn.sendall(b"\x05\x00")
    t = threading.Thread(target=answer, daemon=True)
    t.start()

    @contextmanager
    def tunnel():
        yield f"socks5://127.0.0.1:{port}"
    monkeypatch.setattr(net, "tor_proxy_url", tunnel)
    assert routes.ROUTES["tor"].check() is None
    t.join(5)
    srv.close()
    assert "Error" in (routes.ROUTES["tor"].check() or "")      # nothing listens now


CFG = parse_browser_config({"hosts": {"h": {"kind": "local"}},
                            "profiles": {"research": {"host": "h", "port": 1}, "research-tor": {"host": "h", "port": 2}},
                            "search": {"profile": "research", "tor_profile": "research-tor", "tor": "ask"}})


@pytest.mark.parametrize("listed, state, want", [
    (["tor"], {}, ("research-tor", "tor")),
    (["direct"], {}, ("research", "direct")),
    (["tor", "direct"], {}, ("research-tor", "tor")),
    (["tor", "direct"], {"browser_route": "direct"}, ("research", "direct")),    # Tor failed its start check
    (["vpn", "direct"], {"browser_route": "direct"}, ("research", "direct")),   # the vpn failed its start check
    (["direct"], {"browser_route": "tor"}, ("research", "direct")),              # a stale choice off the list
])
def test_the_browser_follows_the_task_s_routes(listed, state, want):
    assert routes.browser_profile(CFG, record(listed, **state)) == want


def test_a_route_off_the_list_is_never_used_by_the_browser():
    rec = record(["vpn"])
    with pytest.raises(routes.RouteUnavailable, match="names no search.vpn_profile"):   # no vpn profile configured
        routes.browser_profile(CFG, rec)
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    with pytest.raises(ValueError, match="names no search.vpn_profile"):
        s._route_profile(CFG)
    rec.routes = []                                         # no route at all: no browser, nothing searched
    asked = []

    async def search(query, **kw):
        asked.append(kw)
        return SimpleNamespace(results=[], tor=False, needs_human=False, live_view=None)
    s.web_search_fn = search
    assert "no route of this task" in s._web_search({"query": "q"})["error"] and asked == []
    no_tor = parse_browser_config({"hosts": {"h": {"kind": "local"}}, "profiles": {"research": {"host": "h", "port": 1}},
                                   "search": {"profile": "research", "tor": "ask"}})
    with pytest.raises(routes.RouteUnavailable, match="search.tor_profile"):     # tor listed, no Tor profile: refused
        routes.browser_profile(no_tor, record(["tor"]))


def test_web_search_goes_the_browser_route():
    asked = []

    async def search(query, **kw):
        asked.append(kw["tor"])
        return SimpleNamespace(results=[], tor=kw["tor"], needs_human=False, live_view=None)
    for listed, state, want in ((["tor", "direct"], {}, True), (["tor", "direct"], {"browser_route": "direct"}, False),
                                (["direct"], {}, False)):
        s = scout.agent.Scout(record(listed, **state), llm=FakeLLM([]), client_factory=mock_client,
                              web_search_fn=search)
        s._web_search({"query": "q"})
    assert asked == [True, False, False]


def test_the_desktop_and_the_own_mailbox_need_direct_among_the_routes():
    assert routes.allows_direct(["tor", "direct"]) and not routes.allows_direct(["tor"])
    s = scout.agent.Scout(record(["tor"]), llm=FakeLLM([]), client_factory=mock_client)
    out = s._desktop_call("desktop_open", {"url": "https://maps.example.org/"})
    assert "no Tor route" in out["error"] and s.rec.denial_hints[0]["gate"] == "desktop-tor"
    assert "--routes tor,direct" in s.rec.denial_hints[0]["unlock"]


# -- the run --------------------------------------------------------------------------------------------------------

def test_a_run_with_tor_alone_and_tor_down_waits_and_never_goes_direct(monkeypatch):
    monkeypatch.setattr(routes, "start_check", routes.real_start_check)
    monkeypatch.setitem(routes.ROUTES, "tor", replace(routes.ROUTES["tor"], check=lambda: "tor answered nothing"))
    opened = []

    def factory(task_routes):
        opened.append(task_routes)
        return mock_client()
    rec = scout.agent.Scout(record(["tor"]), llm=FakeLLM([[call("finish", report="x")]]),
                            client_factory=factory).run()
    assert rec.status == "waiting" and rec.pause_reason == "route-down" and opened == []
    assert "tor answered nothing" in rec.report and "never takes a route" in rec.report
    again = TaskRecord.load(rec.id)
    assert again.routes == ["tor"] and again.pause_reason == "route-down"


def test_a_run_with_tor_then_direct_goes_on_directly_when_tor_is_down(monkeypatch):
    monkeypatch.setattr(routes, "start_check", routes.real_start_check)
    monkeypatch.setitem(routes.ROUTES, "tor", replace(routes.ROUTES["tor"], check=lambda: "tor answered nothing"))
    got = []
    notes = []

    def factory(task_routes):
        got.append(task_routes)
        return mock_client()
    rec = scout.agent.Scout(record(["tor", "direct"]), llm=FakeLLM([[call("finish", report="done")]]),
                            client_factory=factory, notify=notes.append, verify=False).run()
    assert rec.status == "done" and rec.state["browser_route"] == "direct"
    [tr] = got
    assert tr.names == ["tor", "direct"] and tr.verdicts.unavailable("tor") and bool(tr) is True
    assert any("tor route is not used in this run" in n for n in notes)
    saved = json.loads((rec.dir / "task.json").read_text())
    assert saved["routes"] == ["tor", "direct"] and any(v["route"] == "tor" and not v["ok"]
                                                         for v in saved["route_verdicts"])


def test_a_sub_agent_keeps_the_task_s_routes_and_verdicts():
    rec = record(["tor", "direct"], browser_route="direct")
    routes.verdicts_of(rec).record("slow.example", "tor", False, "HTTP 429")
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    child = TaskRecord.create("part", routes=rec.routes)
    s._share_routes(child)
    assert child.routes == ["tor", "direct"] and child.state["browser_route"] == "direct"
    assert routes.verdicts_of(child).bad("slow.example", "tor")


# -- the record and the CLI -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("tor, want", [(True, ["tor"]), (False, ["direct"]), (None, None)])
def test_an_old_record_with_a_tor_choice_loads_as_routes(tor, want):
    rec = TaskRecord.create("old")
    raw = json.loads((rec.dir / "task.json").read_text())
    raw.pop("routes")
    raw.pop("route_verdicts")
    raw["tor"] = tor                                         # as Version 1 and Stages 1-4 wrote it
    (rec.dir / "task.json").write_text(json.dumps(raw))
    old = TaskRecord.load(rec.id)
    assert old.routes == want and old.tor is tor and old.route_verdicts == []
    old.save()
    assert "tor" not in json.loads((rec.dir / "task.json").read_text())      # written as routes from now on
    assert TaskRecord.load(rec.id).routes == want


def test_the_tor_attribute_reads_the_browser_route():
    assert record(["tor", "direct"]).tor is True and record(["direct", "tor"]).tor is False
    assert record([]).tor is True                          # no browser route, no direct: the stricter reading
    assert record(["vpn"]).tor is False and record(["vpn", "tor"]).tor is False     # N2: the browser goes the vpn
    assert record(["vpn", "tor"], browser_route="tor").tor is True
    rec = record(None)
    assert rec.tor is None
    rec.tor = True
    assert rec.routes == ["tor"]


class Stub:
    made: list[TaskRecord] = []

    def __init__(self, rec, **kw):
        Stub.made.append(rec)
        self.rec = rec

    def run(self):
        self.rec.status = "done"
        self.rec.save()
        return self.rec


@pytest.fixture
def stub(monkeypatch):
    Stub.made = []
    monkeypatch.setattr(scout.agent, "Scout", Stub)
    monkeypatch.delenv("SCOUT_ROUTES", raising=False)
    return Stub


def test_run_takes_routes_and_resume_keeps_them(stub, capsys):
    assert scout.cli.main(["run", "--routes", "tor,direct", "q"]) == 0
    rec = stub.made[-1]
    assert TaskRecord.load(rec.id).routes == ["tor", "direct"]
    assert "routes tor, direct" in capsys.readouterr().out
    assert scout.cli.main(["resume", rec.id, "--routes", "tor,direct"]) == 0
    assert "--routes tor,direct ignored" in capsys.readouterr().out
    assert scout.cli.main(["resume", rec.id, "--no-tor"]) == 2
    err = capsys.readouterr().err
    assert "--no-tor conflicts" in err and "routes tor, direct" in err
    assert TaskRecord.load(rec.id).routes == ["tor", "direct"]


def test_run_refuses_bad_or_disagreeing_route_flags(stub, capsys):
    assert scout.cli.main(["run", "--routes", "tor,carrier-pigeon", "q"]) == 2
    assert "unknown route" in capsys.readouterr().err
    assert scout.cli.main(["run", "--routes", "direct", "--tor", "q"]) == 2
    assert "disagree" in capsys.readouterr().err and stub.made == []


def test_the_setting_decides_a_new_task_s_routes(stub, monkeypatch):
    monkeypatch.setenv("SCOUT_ROUTES", "prefer")
    monkeypatch.delenv("SCOUT_TOR", raising=False)
    assert scout.cli.main(["run", "q"]) == 0
    assert stub.made[-1].routes == ["tor", "direct"]


def test_ask_asks_which_routes_on_the_terminal(stub, monkeypatch):
    monkeypatch.setattr(routes, "setting", lambda tor_mode=None: None)       # SCOUT_TOR=ask
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    answers = iter(["tor,nope", "tor,direct"])                               # a bad answer is asked again
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert scout.cli.main(["run", "q"]) == 0
    assert stub.made[-1].routes == ["tor", "direct"]
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False))
    with pytest.raises(SystemExit, match="pass --routes"):
        scout.cli.main(["run", "q2"])


def test_fetch_takes_routes(monkeypatch, tmp_path, capsys):
    asked = []

    @contextmanager
    def fake(routes_, **kw):
        asked.append(routes_)
        raise net.TorUnavailable("tor is down")
        yield
    monkeypatch.setattr(net, "http_client", fake)
    assert scout.cli.main(["fetch", "https://f.example/x.pdf", "--routes", "prefer", "--out", str(tmp_path)]) == 1
    assert asked == [["tor", "direct"]] and capsys.readouterr().out.startswith("FAIL TorUnavailable")
    assert scout.cli.main(["fetch", "https://f.example/x.pdf", "--routes", "nope", "--out", str(tmp_path)]) == 2


@pytest.mark.parametrize("status", [307, 308, 503])
def test_unsafe_body_is_never_replayed_by_redirect_or_retry(status):
    sent = []
    def reply(request):
        sent.append((request.url.host, request.content))
        return httpx.Response(status, headers={"location": "https://second.example/"})
    v = routes.Verdicts()
    v.record("second.example", "tor", False, "HTTP 403")
    opened = {name: net.RetryTransport(httpx.MockTransport(reply)) for name in ("tor", "direct")}
    with httpx.Client(transport=net.RouteTransport(list(opened), opened, v), follow_redirects=True) as c:
        if status == 503:
            assert c.post("https://first.example/", content=b"one").status_code == 503
        else:
            with pytest.raises(httpx.RequestError, match="unsafe"):
                c.post("https://first.example/", content=b"one")
    assert sent == [("first.example", b"one")]


@pytest.mark.parametrize("status,headers", [(429, {"retry-after": "600"}), (403, {"cf-mitigated": "challenge"}),
                                            (403, {}), (451, {})])
def test_a_challenge_or_wait_stops_every_route(status, headers):
    now, sent = [1000], []
    v = routes.Verdicts(clock=lambda: now[0])
    def reply(request):
        sent.append(request)
        return httpx.Response(status, headers=headers, text="CAPTCHA")
    opened = {name: net.RetryTransport(httpx.MockTransport(reply)) for name in ("tor", "direct")}
    with httpx.Client(transport=net.RouteTransport(list(opened), opened, v)) as c:
        for path in ("a", "b"):
            assert c.get("https://busy.example/" + path).status_code == status
        assert len(sent) == 1
        if status == 429:
            now[0] += 601
            c.get("https://busy.example/c")
            assert len(sent) == 2


def test_socks_probe_reads_both_bytes_and_reports_eof(monkeypatch):
    from unittest.mock import MagicMock
    sock = MagicMock()
    sock.__enter__.return_value = sock
    monkeypatch.setattr(routes.socket, "create_connection", lambda *a, **k: sock)
    sock.recv.side_effect = [b"\x05", b"\x00", b"\x05", b""]
    assert routes.socks_greets(FAKE_TOR) is None
    assert "EOF" in routes.socks_greets(FAKE_TOR)


def test_tor_tunnel_loss_after_start_pauses_the_run(wire, monkeypatch):
    monkeypatch.setattr(routes, "socks_greets", lambda url: "proxy gone")
    wire.fail["tor", "file.example"] = httpx.ConnectError("refused")
    rec = scout.agent.Scout(record(["tor"]), llm=FakeLLM([[call("fetch_page", url="https://file.example/")]]),
                            client_factory=lambda r: net.http_client(r, **FAST)).run()
    assert (rec.status, rec.pause_reason) == ("waiting", "route-down")
    assert wire.seen == [("tor", "file.example")]
    assert rec.steps[-1].tool == "fetch_page" and not rec.steps[-1].ok


def test_slot_pins_any_allowed_browser_route_and_recovers():
    from scout import site_profiles
    site_profiles.add("private", ["example.org"], base="research-tor")
    site_profiles.add("ordinary", ["example.org"], base="research")
    rec = record(["tor", "direct"])
    rec.slot = "ordinary"
    assert not scout.cli._slot_refused(rec.slot, scout.cli._browser_goes_tor(rec.routes))
    routes.choose(rec, {"tor": None, "direct": None})
    assert routes.browser_route(rec) == "direct"
    rec.slot = "private"
    with pytest.raises(routes.RouteUnavailable, match="private"):
        routes.choose(rec, {"tor": "not running", "direct": None})
    assert not scout.cli._slot_refused(rec.slot, scout.cli._browser_way_of(rec))
    routes.choose(rec, {"tor": None, "direct": None})
    assert routes.browser_route(rec) == "tor" and rec.routes == ["tor", "direct"]


def test_lead_replay_refreshes_failed_tunnel_but_keeps_host_verdict(wire, monkeypatch):
    from scout import leads
    from test_v2_n4 import Host, run, DOWNLOAD, FINISH
    host = Host()
    rec = run([[DOWNLOAD], [FINISH]], host)
    rec.routes = ["tor"]
    v = routes.verdicts_of(rec)
    v.record("*", "tor", False, "offline")
    v.record("other.example", "tor", False, "HTTP 403")
    monkeypatch.setitem(routes.ROUTES, "tor", replace(routes.ROUTES["tor"], check=lambda: None))
    host.up = True
    monkeypatch.setattr(net, "_inner", lambda proxy: httpx.MockTransport(host))
    assert leads.retry(rec, early=True)[0]["ok"]
    assert wire.opened == ["tor"] and v.bad("other.example", "tor")


@pytest.mark.parametrize("extra,expected", [("", 2), (" Verify you are human", 1), (" CAPTCHA", 1)])
def test_direct_file_subscription_denial_does_not_override_a_challenge(extra, expected):
    sent = []
    def reply(request):
        sent.append(request)
        return httpx.Response(403, text="This article is for subscribers only." + extra)
    transport = net.RouteTransport(["direct"], {"direct": httpx.MockTransport(reply)}, routes.Verdicts())
    with httpx.Client(transport=transport) as c:
        for path in ("a", "b"):
            assert c.get("https://publisher.example/" + path).status_code == 403
    assert len(sent) == expected


def test_a_maintenance_wait_stays_a_503_until_expiry():
    sent = []
    def reply(request):
        sent.append(request)
        return httpx.Response(503, headers={"Retry-After": "120"})
    transport = net.RouteTransport(["direct"], {"direct": httpx.MockTransport(reply)}, routes.Verdicts())
    with httpx.Client(transport=transport) as c:
        for path in ("a", "b"):
            r = c.get("https://busy.example/" + path)
            assert r.status_code == 503 and int(r.headers["retry-after"]) >= 119
    assert len(sent) == 1


def test_early_outage_retry_still_obeys_a_new_rate_limit(monkeypatch):
    from scout import leads
    from test_v2_n4 import Host, run, DOWNLOAD, FINISH
    host = Host()
    rec = run([[DOWNLOAD], [FINISH]], host)
    rec.routes = ["direct"]
    v = routes.verdicts_of(rec)
    v.record("files.example", "direct", False, "HTTP 429", seconds=120, stop=429)
    host.up = True
    host.asked.clear()
    monkeypatch.setattr(net, "_inner", lambda proxy: httpx.MockTransport(host))
    assert not leads.retry(rec, early=True)[0]["ok"]
    assert not host.asked and v.verdict("files.example", "direct")["stop"] == 429
