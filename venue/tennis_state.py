"""Estado de partido de tenis EN VIVO (data feed puro) — normaliza el feed de
Live Tennis API a la misma gramática de live-state que ya consume `venue/ticks.py`.

Motivación: `tick_rows_from_event` (venue/ticks.py) rellena las columnas de estado
en vivo del tick table (`score`, `game_status`, `period`) leyendo el objeto `sports`
que Polymarket embebe — una forma pensada para fútbol (score "1-0", elapsed, period).
Para tenis ese embed es pobre/ausente: falta el saque, el marcador por sets/games/
points y el estado de break. Este módulo aporta esa capa como DATA feed externo:

  - `TennisMatchState`: estado normalizado de un partido (sets/games/points, saque,
    flag de break a TRES valores, y status retired/walkover/completed).
  - `match_state_from_record(rec)`: parseo PURO de un registro del feed (sin red).
  - `tick_live_state(state)`: proyecta el estado al vocabulario del tick table
    (`score`/`game_status`/`period`) para que un recorder de tenis lo escriba igual
    que hace hoy con el embed de Polymarket.
  - `LiveTennisStateSource`: fetch fino del feed (única parte con red; los tests no
    la ejercen — se prueban las funciones puras con registros fake).

Feed: Live Tennis API (livetennisapi.com). Tier FREE = live scores + match-state +
players(ranking+Elo) + fixtures, 30 req/min y 100 req/día, sin tarjeta; key en
https://livetennisapi.com/subscribe/free . El WS push y el modelo de probabilidad
son ULTRA (de pago) — este módulo NO los usa: sólo estado observado del partido.

Base: https://api.livetennisapi.com/api/public/v1 · header X-API-Key ·
respuestas {"data":[...]} . Toolkit de referencia (MIT):
https://github.com/livetennisapi/polymarket-tennis
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

# Flag de break a tres valores: receptor a un punto de quebrar el saque.
BREAK_YES = "Yes"
BREAK_NO = "No"
BREAK_UNDEF = "UNDEF"  # saque desconocido → no se puede afirmar ni negar

# game_status normalizado (mismo vocabulario que la columna del tick table).
STATUS_LIVE = "live"
STATUS_COMPLETED = "completed"
STATUS_RETIRED = "retired"
STATUS_WALKOVER = "walkover"

_POINT_ORDER = {"0": 0, "15": 1, "30": 2, "40": 3, "AD": 4}
_SERVER_ON_SUB_GAME = {"0", "15", "30"}  # saque por debajo de 40 → receptor a 40 = break


def _norm_status(raw: str | None) -> str:
    """Mapea el status del feed al vocabulario game_status del tick table."""
    s = (raw or "").strip().lower()
    if s in {"retired", "ret", "retirement"}:
        return STATUS_RETIRED
    if s in {"walkover", "wo", "w/o"}:
        return STATUS_WALKOVER
    if s in {"completed", "finished", "final", "ended", "complete"}:
        return STATUS_COMPLETED
    # live / inprogress / in_progress / playing / '' → en curso
    return STATUS_LIVE


def _pair(obj: Any) -> tuple[Any, Any]:
    """Extrae (p1, p2) de un sub-objeto del score, sea dict {'p1':..,'p2':..} o
    lista/tupla [p1, p2]. Defensivo: devuelve (None, None) si no hay forma."""
    if obj is None:
        return (None, None)
    if isinstance(obj, dict):
        return (obj.get("p1"), obj.get("p2"))
    if isinstance(obj, (list, tuple)) and len(obj) >= 2:
        return (obj[0], obj[1])
    return (None, None)


def _point_str(v: Any) -> str | None:
    """Normaliza un valor de punto ('0'|'15'|'30'|'40'|'AD') como string."""
    if v is None:
        return None
    s = str(v).strip().upper()
    if s in ("A", "AD", "ADV"):
        return "AD"
    return s if s in _POINT_ORDER else s or None


def break_point_flag(
    server_point: str | None,
    receiver_point: str | None,
    server: int | None,
    *,
    in_tiebreak: bool,
) -> str:
    """Flag de break a TRES valores para el punto en juego.

    - UNDEF: el saque es desconocido → no se puede decidir.
    - No: dentro de un tiebreak (el concepto de break no aplica; se suprime).
    - Yes: el receptor está a un punto de quebrar → receptor en AD, o receptor en 40
      con el sacador en 0/15/30 (40-40 es iguales, NO es break).
    - No: cualquier otro caso.
    """
    if server is None:
        return BREAK_UNDEF
    if in_tiebreak:
        return BREAK_NO
    if receiver_point == "AD":
        return BREAK_YES
    if receiver_point == "40" and (server_point in _SERVER_ON_SUB_GAME):
        return BREAK_YES
    return BREAK_NO


@dataclass(frozen=True)
class TennisMatchState:
    """Estado observado de un partido de tenis en vivo (puro, sin probabilidad)."""

    match_id: str
    player_home: str | None
    player_away: str | None
    status: str                       # game_status normalizado (STATUS_*)
    server: int | None                # 1 | 2 | None (desconocido)
    sets: tuple[Any, Any]             # (home, away) por sets ganados
    games: tuple[Any, Any]            # (home, away) games del set actual
    points: tuple[str | None, str | None]  # (home, away) puntos del game actual
    in_tiebreak: bool
    break_point: str                  # BREAK_YES | BREAK_NO | BREAK_UNDEF

    @property
    def is_live(self) -> bool:
        return self.status == STATUS_LIVE

    @property
    def score_line(self) -> str:
        """Marcador compacto: 'sets | games | points' de lo que haya."""
        parts = []
        for label, (h, a) in (("sets", self.sets), ("games", self.games)):
            if h is not None or a is not None:
                parts.append(f"{h if h is not None else '-'}-{a if a is not None else '-'}")
        ph, pa = self.points
        if ph is not None or pa is not None:
            parts.append(f"{ph or '-'}-{pa or '-'}")
        return " ".join(parts)


def _detect_tiebreak(points_home: str | None, points_away: str | None,
                     score: dict) -> bool:
    """Tiebreak si el feed lo marca, o si los puntos son numéricos altos (>=5)."""
    if score.get("tiebreak") or score.get("is_tiebreak"):
        return True
    for p in (points_home, points_away):
        if p is not None and p not in _POINT_ORDER:
            # En tiebreak los puntos son enteros (0,1,2,…), no 15/30/40.
            try:
                if int(p) >= 0:
                    return True
            except (TypeError, ValueError):
                pass
    return False


def match_state_from_record(rec: dict) -> TennisMatchState:
    """Convierte un registro del feed Live Tennis API en `TennisMatchState`.

    Forma esperada (tier FREE): {id, status, players:{p1:{name}, p2:{name}},
    score:{sets, games, points, server}} . Todo el acceso es defensivo (.get):
    un campo ausente degrada a None, nunca revienta.
    """
    players = rec.get("players") or {}
    p1 = players.get("p1") or {}
    p2 = players.get("p2") or {}
    score = rec.get("score") or {}

    sets = _pair(score.get("sets"))
    games = _pair(score.get("games"))
    raw_ph, raw_pa = _pair(score.get("points"))
    points_home, points_away = _point_str(raw_ph), _point_str(raw_pa)

    server = score.get("server")
    server = int(server) if server in (1, 2, "1", "2") else None

    in_tiebreak = _detect_tiebreak(points_home, points_away, score)

    # El punto del sacador vs el del receptor depende de quién saca.
    if server == 1:
        server_pt, receiver_pt = points_home, points_away
    elif server == 2:
        server_pt, receiver_pt = points_away, points_home
    else:
        server_pt, receiver_pt = None, None

    flag = break_point_flag(server_pt, receiver_pt, server, in_tiebreak=in_tiebreak)

    return TennisMatchState(
        match_id=str(rec.get("id") or ""),
        player_home=(p1.get("name") if isinstance(p1, dict) else None),
        player_away=(p2.get("name") if isinstance(p2, dict) else None),
        status=_norm_status(rec.get("status")),
        server=server,
        sets=sets,
        games=games,
        points=(points_home, points_away),
        in_tiebreak=in_tiebreak,
        break_point=flag,
    )


def tick_live_state(state: TennisMatchState) -> dict:
    """Proyecta el estado al vocabulario de columnas live del tick table.

    Devuelve las mismas claves que `venue/ticks.py:tick_rows_from_event` produce
    desde el embed de Polymarket (`score`, `period`, `game_status`), más los
    campos nativos de tenis (`server`, `break_point`) que aquel no puede dar.
    Un recorder de tenis mergea esto en la fila del tick igual que hoy con fútbol.
    """
    return {
        "score": state.score_line or None,
        "period": f"set:{state.sets[0]}-{state.sets[1]}" if state.sets != (None, None) else None,
        "game_status": state.status,
        "server": state.server,
        "break_point": state.break_point,
    }


# ── fetch fino del feed (única parte con red; los tests usan registros fake) ──

BASE_URL = "https://api.livetennisapi.com/api/public/v1"


class LiveTennisStateSource:
    """Fuente de estado en vivo del feed Live Tennis API (read-only, tier FREE).

    Mirror del patrón lazy de `research/functions/polymarket_live.py`: la sesión y
    la key se resuelven en el primer `__call__`; sin red a nivel de import. La key
    del tier FREE (30 req/min, 100 req/día) se toma de `LIVE_TENNIS_API_KEY`.
    """

    def __init__(self, *, api_key: str | None = None, base_url: str = BASE_URL,
                 timeout: int = 15, session: Any | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._api_key = api_key
        self._session = session

    def _key(self) -> str:
        key = self._api_key or os.getenv("LIVE_TENNIS_API_KEY")
        if not key:
            raise RuntimeError(
                "Falta LIVE_TENNIS_API_KEY (tier FREE en "
                "https://livetennisapi.com/subscribe/free)."
            )
        return key

    def live(self) -> list[TennisMatchState]:
        """Estado normalizado de todos los partidos en vivo del feed."""
        import requests  # lazy: sólo cuando se hace red de verdad

        sess = self._session or requests
        resp = sess.get(
            f"{self.base_url}/live",
            headers={"X-API-Key": self._key()},
            timeout=self.timeout,
        )
        resp.raise_for_status()
        payload = resp.json() or {}
        return [match_state_from_record(r) for r in (payload.get("data") or [])]
