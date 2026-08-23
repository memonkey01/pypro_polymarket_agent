"""Tests de venue/tennis_state.py (normalización PURA del feed Live Tennis API).

Sin red: se ejercitan las funciones puras con registros fake y un fixture JSON;
`LiveTennisStateSource.live()` se prueba con una sesión falsa (no toca la red).
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from venue.tennis_state import (
    BREAK_NO,
    BREAK_UNDEF,
    BREAK_YES,
    STATUS_LIVE,
    STATUS_RETIRED,
    STATUS_WALKOVER,
    LiveTennisStateSource,
    break_point_flag,
    match_state_from_record,
    tick_live_state,
)

FIXTURE = Path(__file__).resolve().parent.parent / "fixtures" / "live_tennis_feed.json"


def _rec(points, server, status="live", tiebreak=False):
    return {
        "id": "lt_1",
        "status": status,
        "players": {"p1": {"name": "A"}, "p2": {"name": "B"}},
        "score": {"sets": {"p1": 1, "p2": 0}, "games": {"p1": 4, "p2": 5},
                  "points": points, "server": server, "tiebreak": tiebreak},
    }


def test_break_flag_three_valued():
    # receptor (p2) en 40, sacador (p1) en 30 → break point
    assert break_point_flag("30", "40", 1, in_tiebreak=False) == BREAK_YES
    # receptor en AD → break point
    assert break_point_flag("40", "AD", 1, in_tiebreak=False) == BREAK_YES
    # iguales 40-40 → NO es break
    assert break_point_flag("40", "40", 1, in_tiebreak=False) == BREAK_NO
    # sacador domina 40-15 → no
    assert break_point_flag("40", "15", 1, in_tiebreak=False) == BREAK_NO
    # saque desconocido → UNDEF
    assert break_point_flag("30", "40", None, in_tiebreak=False) == BREAK_UNDEF
    # dentro de tiebreak → suprimido (No), aunque los puntos parezcan de break
    assert break_point_flag("30", "40", 1, in_tiebreak=True) == BREAK_NO


def test_record_break_point_for_receiver():
    # p1 saca (server=1), p2 recibe en 40 con sacador en 30 → break point Yes
    st = match_state_from_record(_rec({"p1": "30", "p2": "40"}, server=1))
    assert st.status == STATUS_LIVE
    assert st.server == 1
    assert st.sets == (1, 0) and st.games == (4, 5)
    assert st.points == ("30", "40")
    assert st.break_point == BREAK_YES
    assert st.is_live is True


def test_record_server_unknown_is_undef():
    st = match_state_from_record(_rec({"p1": "30", "p2": "40"}, server=None))
    assert st.server is None
    assert st.break_point == BREAK_UNDEF


def test_record_ad_receiver_when_p2_serves():
    # p2 saca; p1 (receptor) en AD → break point Yes
    st = match_state_from_record(_rec({"p1": "AD", "p2": "40"}, server=2))
    assert st.server == 2
    assert st.break_point == BREAK_YES


def test_tiebreak_suppresses_break_flag():
    st = match_state_from_record(_rec({"p1": "5", "p2": "6"}, server=1, tiebreak=True))
    assert st.in_tiebreak is True
    assert st.break_point == BREAK_NO


def test_status_mapping_retired_and_walkover():
    assert match_state_from_record(_rec({}, 1, status="ret")).status == STATUS_RETIRED
    assert match_state_from_record(_rec({}, 1, status="w/o")).status == STATUS_WALKOVER
    assert match_state_from_record(_rec({}, 1, status="Finished")).status == "completed"


def test_missing_fields_degrade_not_crash():
    st = match_state_from_record({"id": 42})
    assert st.match_id == "42"
    assert st.player_home is None and st.player_away is None
    assert st.sets == (None, None) and st.points == (None, None)
    assert st.server is None
    assert st.break_point == BREAK_UNDEF
    assert st.score_line == ""


def test_tick_live_state_projects_tick_vocabulary():
    st = match_state_from_record(_rec({"p1": "30", "p2": "40"}, server=1))
    live = tick_live_state(st)
    # mismas claves que produce venue/ticks.py + los campos nativos de tenis
    assert set(live) == {"score", "period", "game_status", "server", "break_point"}
    assert live["game_status"] == STATUS_LIVE
    assert live["server"] == 1
    assert live["break_point"] == BREAK_YES
    assert "40" in live["score"]


def test_fixture_feed_parses_all_records():
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    states = [match_state_from_record(r) for r in payload["data"]]
    assert [s.status for s in states] == [STATUS_LIVE, STATUS_RETIRED, STATUS_WALKOVER]
    live0 = states[0]
    assert live0.player_home == "C. Alcaraz" and live0.player_away == "J. Sinner"
    # p1 saca en 30, p2 recibe en 40 → break point
    assert live0.break_point == BREAK_YES
    # walkover sin score → línea vacía, sin excepción
    assert states[2].score_line == ""


def test_source_uses_injected_session_no_network():
    payload = json.loads(FIXTURE.read_text(encoding="utf-8"))
    captured = {}

    def fake_get(url, headers=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    src = LiveTennisStateSource(api_key="k-test", session=SimpleNamespace(get=fake_get))
    states = src.live()
    assert captured["url"].endswith("/live")
    assert captured["headers"]["X-API-Key"] == "k-test"
    assert len(states) == 3
    assert states[0].break_point == BREAK_YES
