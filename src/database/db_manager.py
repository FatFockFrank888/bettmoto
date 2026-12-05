"""SQLite-lager (data/betting_engine.db): spelardata, odds-cache och analyserade matcher.

All tid lagras som UTC ISO-8601. Sannolikheter/procent för tennisspelare lagras som andelar 0-1.
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence

DEFAULT_DB_PATH: Path = Path(__file__).resolve().parents[2] / "data" / "betting_engine.db"

SCHEMA: str = """
CREATE TABLE IF NOT EXISTS tennis_players (
    player_id TEXT PRIMARY KEY,           -- 'ATP_104925' / 'WTA_201234' (tour-prefix undviker id-kollisioner)
    tour TEXT NOT NULL CHECK (tour IN ('ATP','WTA')),
    full_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    hand TEXT NOT NULL DEFAULT 'U' CHECK (hand IN ('R','L','U')),
    height_cm REAL,
    elo_overall REAL,
    elo_hard REAL,
    elo_clay REAL,
    elo_grass REAL,
    spw_pct REAL,                         -- andel 0-1, NULL om för litet urval
    rpw_pct REAL,
    overall_win_pct REAL,
    win_vs_lefty_pct REAL,
    win_vs_tall_pct REAL,                 -- mot motståndare >= 193 cm
    win_vs_short_pct REAL,                -- mot motståndare <= 180 cm
    minutes_played_7d REAL,               -- NULL när källdata saknar speltid (aldrig gissat)
    matches_played_7d INTEGER,            -- antal matcher senaste 7 dagarna enligt ESPN
    last_match_date TEXT,                 -- datum för senast kända avslutade ESPN-match (UTC ISO), NULL om ingen i fönstret
    last_match_sets_played INTEGER,       -- antal set i den matchen (proxy för matchlängd, ej gissade minuter)
    last_match_total_games INTEGER,       -- summa games bägge spelare i den matchen (grövre proxy, NULL om ofullständig data)
    espn_id TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tennis_players_norm ON tennis_players (tour, normalized_name);

CREATE TABLE IF NOT EXISTS odds_cache (
    cache_key TEXT PRIMARY KEY,
    json_payload TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS analyzed_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    match_id TEXT NOT NULL,
    sport TEXT NOT NULL,
    match_name TEXT NOT NULL,
    market TEXT NOT NULL,
    selection TEXT NOT NULL,
    odds REAL NOT NULL,
    no_vig_prob REAL NOT NULL,
    model_prob REAL NOT NULL,
    edge_pct REAL NOT NULL,
    stake_sek REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    profit_sek REAL,
    created_at TEXT NOT NULL,
    UNIQUE (match_id, market, selection)
);

CREATE TABLE IF NOT EXISTS tournament_surfaces (
    normalized_name TEXT PRIMARY KEY,     -- se src/data_fetchers/tournament_surface.py
    surface TEXT NOT NULL CHECK (surface IN ('hard','clay','grass')),
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nba_league_averages (
    season_id INTEGER PRIMARY KEY,        -- NBA-säsongens startår, se src/data_fetchers/stat_api_nba.py
    avg_pace REAL NOT NULL,
    avg_ortg REAL NOT NULL,
    updated_at TEXT NOT NULL
);

-- STAT-API:s game_team_stats per avslutad match och lag (ändras aldrig efter slutsignal) - sparas
-- permanent så att varje match bara hämtas EN gång (ett API-anrop per match, ingen bulk-väg finns).
CREATE TABLE IF NOT EXISTS nba_game_team_stats (
    game_id INTEGER NOT NULL,
    team_id INTEGER NOT NULL,
    pace REAL,
    ortg REAL,
    drtg REAL,
    possessions REAL,
    PRIMARY KEY (game_id, team_id)
);

-- Regression mot ligasnittet (empirisk Bayes, se src/models/nba_regression.py), en rad per säsong.
CREATE TABLE IF NOT EXISTS nba_regression (
    season_id INTEGER PRIMARY KEY,
    tau2_ortg REAL NOT NULL,      -- sann spridning mellan lagens ORtg (varians)
    sigma2_ortg REAL NOT NULL,    -- brus per match inom ett lag (varians)
    tau2_drtg REAL NOT NULL,
    sigma2_drtg REAL NOT NULL,
    n_teams INTEGER NOT NULL,
    mean_games REAL NOT NULL,
    updated_at TEXT NOT NULL,
    margin_sd REAL,               -- modellens UPPMÄTTA felspridning (walk-forward), NULL om för få matcher
    total_sd REAL,
    n_evaluated INTEGER,
    sample_pace REAL,             -- ligasnitt över SAMMA 30-matchersurval som lagens (konsistent nämnare)
    sample_ortg REAL
);

-- Modell mot marknad (2026-11-30): HUVUDLINJERNA per match (h2h, huvudhandikapp, huvudtotal) med
-- modellens och marknadens sannolikhet, senaste värdet före matchstart. Rättas som spel. Ger tusentals
-- jämförbara datapunkter (modellens log-loss mot marknadens) i stället för bara de få spel som läggs.
CREATE TABLE IF NOT EXISTS line_snapshots (
    match_id TEXT NOT NULL,
    sport TEXT NOT NULL,
    market TEXT NOT NULL,
    selection TEXT NOT NULL,
    pick TEXT,
    line REAL,
    model_prob REAL NOT NULL,     -- villkorad på ej push (samma som beslutet)
    no_vig_prob REAL NOT NULL,
    odds REAL NOT NULL,
    start_time TEXT,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN',   -- OPEN -> WON/LOST/VOID
    PRIMARY KEY (match_id, market, selection)
);

-- KONSENSUSMOTORN fas A (2026-12-01): skarpa referenspriser per källa (pinnacle/draftkings/smarkets) och
-- Kambis eget bästa pris (source 'kambi') per match, marknad, sida och EXAKT linje. first_* = första
-- observationen, odds/fair_prob = senaste FÖRE start (fryses vid start) = källans stängning.
-- line_key = round(linje x 1000), -999999 för h2h/x12 (NULL i en primärnyckel är inte unik i SQLite).
CREATE TABLE IF NOT EXISTS ref_quotes (
    match_id TEXT NOT NULL,
    sport TEXT NOT NULL,
    source TEXT NOT NULL,
    market TEXT NOT NULL,
    side TEXT NOT NULL,
    line_key INTEGER NOT NULL,
    line REAL,
    is_main INTEGER NOT NULL DEFAULT 1,
    first_odds REAL NOT NULL,
    first_fair REAL NOT NULL,
    first_at TEXT NOT NULL,
    odds REAL NOT NULL,
    fair_prob REAL NOT NULL,
    updated_at TEXT NOT NULL,
    src_open_odds REAL,
    src_open_fair REAL,
    limit_amt REAL,
    book TEXT,
    start_time TEXT,
    PRIMARY KEY (match_id, source, market, side, line_key)
);

-- Kambi-linjer med värde mot den skarpa konsensusen (fas A: skuggläge, inga pengar). Första gången
-- värdet passerar golvet sparas priset (= "spelögonblicket"); max_value_pct följer det högsta sedan.
-- Utvärderas med CLV mot referensernas stängning (ref_quotes) - kräver ingen rättning.
CREATE TABLE IF NOT EXISTS ref_candidates (
    match_id TEXT NOT NULL,
    sport TEXT NOT NULL,
    market TEXT NOT NULL,
    side TEXT NOT NULL,
    line_key INTEGER NOT NULL,
    line REAL,
    match_name TEXT,
    is_main INTEGER NOT NULL DEFAULT 1,
    odds REAL NOT NULL,
    book TEXT,
    ref_fair REAL NOT NULL,
    sources_json TEXT NOT NULL,
    value_pct REAL NOT NULL,
    max_value_pct REAL NOT NULL,
    first_at TEXT NOT NULL,
    start_time TEXT,
    PRIMARY KEY (match_id, market, side, line_key)
);

-- Konsensusmotorn fas B: motorns BESLUT i skugga - första körningen då marknaden har ett spelbart utfall
-- (samma regler som ett riktigt förslag), EN rad per match och marknad, med oddset och värdet just då.
-- Släpp/stäng-grinden mäter CLV på exakt dessa - det motorn faktiskt skulle ha spelat.
CREATE TABLE IF NOT EXISTS engine_shadow (
    match_id TEXT NOT NULL,
    sport TEXT NOT NULL,
    market TEXT NOT NULL,
    side TEXT NOT NULL,
    line_key INTEGER NOT NULL,
    line REAL,
    odds REAL NOT NULL,
    fair_prob REAL NOT NULL,
    value_pct REAL NOT NULL,
    is_main INTEGER NOT NULL DEFAULT 1,
    first_at TEXT NOT NULL,
    start_time TEXT,
    strength INTEGER,
    strength_parts TEXT,
    PRIMARY KEY (match_id, market)
);

-- Prisspår (fotbollsuppgradering B1/B2, 2026-12-02): Kambis pris och Pinnacles rättvisa sannolikhet för varje
-- spelbar linje, en rad bara när något av dem ändrats sedan förra raden. Visar HUR LÄNGE Kambi ligger kvar när den
-- skarpa marknaden flyttat sig (fördröjningen = kanten) och när före avspark den är störst.
CREATE TABLE IF NOT EXISTS ref_track (
    match_id TEXT NOT NULL,
    sport TEXT NOT NULL,
    market TEXT NOT NULL,
    side TEXT NOT NULL,
    line_key INTEGER NOT NULL,
    ts TEXT NOT NULL,
    kambi_odds REAL NOT NULL,
    pin_fair REAL,
    cons_fair REAL NOT NULL,
    start_time TEXT,
    PRIMARY KEY (match_id, market, side, line_key, ts)
);

-- Generisk key-value-lagring (FAS: "Ta spelet", Telegram-polling) - just nu bara
-- telegram_last_update_id (Telegrams getUpdates kräver ett offset för att inte bearbeta samma
-- knapptryck två gånger - se src/notifications/telegram_sender.py:poll_callback_queries).
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Player props (2026-11-30): ESPN-gamelog per spelare och säsong, hämtas om högst var 6:e timme
-- (src/props/nba_stats.py). Nyckel "espn_id|säsong".
CREATE TABLE IF NOT EXISTS props_gamelog_cache (
    cache_key TEXT PRIMARY KEY,
    games_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);

-- NHL (2026-12-01): ett kompakt aggregat per avslutad grundseriematch ur NHL:s öppna API
-- (src/data_fetchers/nhl_api.py:parse_play_by_play) - hämtas en gång, någonsin.
CREATE TABLE IF NOT EXISTS nhl_games (
    game_id INTEGER PRIMARY KEY,
    season INTEGER NOT NULL,
    start_utc TEXT NOT NULL,
    home TEXT NOT NULL,
    away TEXT NOT NULL,
    record_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_nhl_games_start ON nhl_games(start_utc);

-- NHL-props (2026-12-01): en rad per utespelare och match ur NHL:s statistik-API
-- (src/data_fetchers/nhl_stats.py) - skott, poäng, powerplay-poäng, istid och powerplay-istid (sek).
CREATE TABLE IF NOT EXISTS nhl_player_games (
    player_id INTEGER NOT NULL,
    game_id INTEGER NOT NULL,
    game_date TEXT NOT NULL,
    name TEXT NOT NULL,
    team TEXT NOT NULL,
    opp TEXT NOT NULL,
    home INTEGER NOT NULL,
    pos TEXT NOT NULL,
    toi INTEGER NOT NULL,
    pp_toi INTEGER NOT NULL,
    sog INTEGER NOT NULL,
    goals INTEGER NOT NULL,
    assists INTEGER NOT NULL,
    points INTEGER NOT NULL,
    pp_points INTEGER NOT NULL,
    pp_goals INTEGER NOT NULL,
    PRIMARY KEY (player_id, game_id)
);
CREATE INDEX IF NOT EXISTS idx_nhl_pg_team ON nhl_player_games(team, game_date);
CREATE TABLE IF NOT EXISTS nhl_player_days (
    day TEXT PRIMARY KEY,
    n_rows INTEGER NOT NULL,
    fetched_at TEXT NOT NULL
);
"""

PLAYER_COLUMNS: tuple[str, ...] = (
    "player_id", "tour", "full_name", "normalized_name", "hand", "height_cm",
    "elo_overall", "elo_hard", "elo_clay", "elo_grass", "spw_pct", "rpw_pct",
    "overall_win_pct", "win_vs_lefty_pct", "win_vs_tall_pct", "win_vs_short_pct",
    "minutes_played_7d", "matches_played_7d",
    "last_match_date", "last_match_sets_played", "last_match_total_games", "espn_id",
    "ioc", "recent_matches_json",
)

# Kolumner tillagda i tennis_players efter den ursprungliga SCHEMA-strängen. CREATE TABLE IF NOT EXISTS
# skapar dem redan korrekt i en helt ny databasfil, men en databas som skapades FÖRE detta tillägg
# saknar dem fortfarande - utan denna migrering ger upsert_tennis_players ett sqlite3.OperationalError
# ("has no column named ...") första gången den körs mot en sådan äldre fil (t.ex. den som GitHub
# Actions cachar mellan körningar, se Fas 7).
_TENNIS_PLAYERS_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("last_match_date", "TEXT"),
    ("last_match_sets_played", "INTEGER"),
    ("last_match_total_games", "INTEGER"),
    ("ioc", "TEXT"),                  # landskod (IOC, t.ex. 'SWE') ur Sackmann - sajtens flaggor
    ("recent_matches_json", "TEXT"),  # senaste 10 avslutade matcherna (games för/emot) - analysvyn
)

# Tillagda för "Ta spelet"-flödet (FAS: interface/overlay) - ett PASS-beslut lagras nu först som
# status='SUGGESTED' (väntar på att användaren bekräftar, via sajten eller Telegram) och skickas
# INTE till Google Sheets förrän det bekräftats (confirm_suggested_match). key_factors/risk_flags
# måste sparas HÄR (inte bara skickas till webhooken som tidigare) eftersom bekräftelsen sker i en
# SENARE, separat process (--mode process-taken, triggad av GitHub repository_dispatch) som inte
# har tillgång till det ursprungliga DecisionResult-objektet.
_ANALYZED_MATCHES_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("key_factors_json", "TEXT"),
    ("risk_flags_json", "TEXT"),
    # ETAPP 3 (alla marknader + alt-linjer, 2026-11-30):
    ("line", "REAL"),                         # NULL för h2h; spreads: handikapp sett från `pick`; totals: totalen
    ("pick", "TEXT"),                         # deltagarnamn (h2h/spreads) eller 'Over'/'Under' - graderingens nyckel
    ("bookmaker", "TEXT"),                    # bolaget med bästa priset när förslaget skapades
    ("min_odds", "REAL"),                     # "spelbar till": lägsta odds som fortfarande ger >= 3.2 % edge
    ("p_push", "REAL"),                       # modellens push-sannolikhet (heltalslinjer), annars 0
    ("is_shadow", "INTEGER NOT NULL DEFAULT 0"),   # 1 = skuggspel (REJECT_LOW_EDGE, aldrig live)
    ("start_time", "TEXT"),                   # matchstart UTC ISO - förslag kan inte tas efter start
    ("analysis_json", "TEXT"),                # underlag för sajtens analysvy (senaste-10-serier m.m.)
    # Etapp 4: VARFÖR ett skuggspel inte blev ett riktigt spel - en spärr i taget kan utvärderas:
    # low_edge | questionable | totals_off | match_block. NULL = riktigt spel eller äldre skuggspel.
    ("shadow_reason", "TEXT"),
    # Indraget förslag (status WITHDRAWN): varför den nya analysen inte längre står för det.
    ("withdraw_reason", "TEXT"),
    # Förslag som inte togs (EXPIRED) eller drogs tillbaka (WITHDRAWN) rättas ändå (src/suggestion_ledger.py):
    ("hypo_status", "TEXT"),
    ("hypo_profit_sek", "REAL"),
    # Senast synkade läge till Sheets-fliken "Förslag" (src/sheets_sync/suggestion_sync.py).
    ("sheet_sync", "TEXT"),
    # Konsensusmotorn fas B (2026-12-01): 'konsensus' = förslaget kommer från skarp konsensus mot Kambi,
    # NULL = från en egen modell. Modellernas prövning av öppna förslag rör aldrig motorns och tvärtom.
    ("engine", "TEXT"),
)

# Spelstatusar (analyzed_matches.status):
#   SUGGESTED -> (Ta spelet) -> PENDING -> WON/LOST/VOID     riktiga spel
#   SUGGESTED -> (matchen startade utan att spelet togs) -> EXPIRED
#   SUGGESTED -> (ny analys står inte längre för förslaget) -> WITHDRAWN   (suggestion_review.py)
#   SHADOW -> WON/LOST/VOID                                   skuggspel (is_shadow=1), bara lokalt
SIDE_MARKETS: tuple[str, ...] = ("h2h", "spreads")   # "sidan" av en match - högst ETT spel per match
TOTAL_MARKETS: tuple[str, ...] = ("totals",)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_utc(raw: Optional[str]) -> Optional[datetime]:
    """ISO-sträng -> tz-medveten datetime. En naiv tid tolkas som UTC (all tid i projektet lagras
    som UTC) så att jämförelser mot datetime.now(timezone.utc) aldrig ger TypeError. None om oläsbar."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


class DatabaseManager:
    def __init__(self, db_path: Optional[str | Path] = None) -> None:
        self.db_path: Path = Path(db_path) if db_path is not None else DEFAULT_DB_PATH
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA)
            existing = {row[1] for row in conn.execute("PRAGMA table_info(tennis_players)")}
            for col, sql_type in _TENNIS_PLAYERS_MIGRATIONS:
                if col not in existing:
                    conn.execute(f"ALTER TABLE tennis_players ADD COLUMN {col} {sql_type}")
            existing_reg = {row[1] for row in conn.execute("PRAGMA table_info(nba_regression)")}
            for col, sql_type in (("margin_sd", "REAL"), ("total_sd", "REAL"), ("n_evaluated", "INTEGER"),
                                  ("sample_pace", "REAL"), ("sample_ortg", "REAL")):
                if col not in existing_reg:
                    conn.execute(f"ALTER TABLE nba_regression ADD COLUMN {col} {sql_type}")
            existing_es = {row[1] for row in conn.execute("PRAGMA table_info(engine_shadow)")}
            for col, sql_type in (("strength", "INTEGER"), ("strength_parts", "TEXT")):
                if col not in existing_es:
                    conn.execute(f"ALTER TABLE engine_shadow ADD COLUMN {col} {sql_type}")
            existing_am = {row[1] for row in conn.execute("PRAGMA table_info(analyzed_matches)")}
            for col, sql_type in _ANALYZED_MATCHES_MIGRATIONS:
                if col not in existing_am:
                    conn.execute(f"ALTER TABLE analyzed_matches ADD COLUMN {col} {sql_type}")

    # ---------------------------------------------------------------- tennis
    def upsert_tennis_players(self, rows: Sequence[Mapping[str, Any]]) -> int:
        """Skriv/uppdatera spelare. Saknade nycklar blir NULL (aldrig gissade värden)."""
        now = utc_now_iso()
        cols = PLAYER_COLUMNS + ("updated_at",)
        placeholders = ", ".join("?" for _ in cols)
        updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c != "player_id")
        sql = (
            f"INSERT INTO tennis_players ({', '.join(cols)}) VALUES ({placeholders}) "
            f"ON CONFLICT(player_id) DO UPDATE SET {updates}"
        )
        payload = []
        for row in rows:
            values = [row.get(c) for c in PLAYER_COLUMNS]
            if values[PLAYER_COLUMNS.index("hand")] is None:
                values[PLAYER_COLUMNS.index("hand")] = "U"
            payload.append((*values, now))
        with self.connect() as conn:
            conn.executemany(sql, payload)
        return len(payload)

    def get_tennis_players(self, tour: Optional[str] = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if tour:
                cur = conn.execute("SELECT * FROM tennis_players WHERE tour = ?", (tour.upper(),))
            else:
                cur = conn.execute("SELECT * FROM tennis_players")
            return [dict(r) for r in cur.fetchall()]

    def get_name_index(self, tour: str) -> dict[str, str]:
        """{normalized_name: player_id} för entity_resolver."""
        with self.connect() as conn:
            cur = conn.execute(
                "SELECT normalized_name, player_id FROM tennis_players WHERE tour = ?", (tour.upper(),)
            )
            return {r["normalized_name"]: r["player_id"] for r in cur.fetchall()}

    # ------------------------------------------------------- turneringsunderlag
    def upsert_tournament_surfaces(self, mapping: Mapping[str, str]) -> int:
        """mapping: {normaliserat_turneringsnamn: 'hard'/'clay'/'grass'} (se tournament_surface.py)."""
        now = utc_now_iso()
        with self.connect() as conn:
            conn.executemany(
                "INSERT INTO tournament_surfaces (normalized_name, surface, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(normalized_name) DO UPDATE SET surface=excluded.surface, updated_at=excluded.updated_at",
                [(name, surface, now) for name, surface in mapping.items()],
            )
        return len(mapping)

    def get_tournament_surface_index(self) -> dict[str, str]:
        """{normaliserat_turneringsnamn: 'hard'/'clay'/'grass'} - hela tabellen."""
        with self.connect() as conn:
            cur = conn.execute("SELECT normalized_name, surface FROM tournament_surfaces")
            return {r["normalized_name"]: r["surface"] for r in cur.fetchall()}

    # --------------------------------------------------------- NBA-ligasnitt
    def upsert_nba_league_averages(self, season_id: int, avg_pace: float, avg_ortg: float) -> None:
        """Se src/data_fetchers/stat_api_nba.py - beräknat ur ett riktigt stickprov, inte gissat."""
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO nba_league_averages (season_id, avg_pace, avg_ortg, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(season_id) DO UPDATE SET "
                "avg_pace=excluded.avg_pace, avg_ortg=excluded.avg_ortg, updated_at=excluded.updated_at",
                (season_id, avg_pace, avg_ortg, utc_now_iso()),
            )

    def get_nba_league_averages(self, season_id: int) -> Optional[dict[str, float]]:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT avg_pace, avg_ortg FROM nba_league_averages WHERE season_id = ?", (season_id,)
            ).fetchone()
        return {"avg_pace": row["avg_pace"], "avg_ortg": row["avg_ortg"]} if row else None

    # ------------------------------------------------------------------- NHL
    def save_nhl_game(self, rec: Mapping[str, Any]) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO nhl_games (game_id, season, start_utc, home, away, record_json, fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (int(rec["game_id"]), int(rec["season"]), rec["start_utc"], rec["home"], rec["away"],
                 json.dumps(rec, ensure_ascii=False), utc_now_iso()))

    def nhl_game_ids(self) -> set[int]:
        with self.connect() as conn:
            return {r[0] for r in conn.execute("SELECT game_id FROM nhl_games")}

    def get_nhl_games(self, since_utc: Optional[str] = None, before_utc: Optional[str] = None) -> list[dict[str, Any]]:
        """Sparade NHL-matcher (aggregaten) i starttidsordning, valfritt inom [since, before)."""
        sql, args = "SELECT record_json FROM nhl_games WHERE 1=1", []
        if since_utc:
            sql, args = sql + " AND start_utc >= ?", args + [since_utc]
        if before_utc:
            sql, args = sql + " AND start_utc < ?", args + [before_utc]
        with self.connect() as conn:
            rows = conn.execute(sql + " ORDER BY start_utc, game_id", args).fetchall()
        return [json.loads(r[0]) for r in rows]

    _NHL_PG_COLS = ("player_id", "game_id", "game_date", "name", "team", "opp", "home", "pos", "toi", "pp_toi",
                    "sog", "goals", "assists", "points", "pp_points", "pp_goals")

    def save_nhl_player_day(self, day: str, rows: Sequence[Mapping[str, Any]]) -> None:
        cols = self._NHL_PG_COLS
        with self.connect() as conn:
            conn.executemany(
                f"INSERT OR REPLACE INTO nhl_player_games ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [tuple(int(r[c]) if c == "home" else r[c] for c in cols) for r in rows])
            conn.execute("INSERT OR REPLACE INTO nhl_player_days (day, n_rows, fetched_at) VALUES (?, ?, ?)",
                         (day, len(rows), utc_now_iso()))

    def get_nhl_player_game(self, player_id: int, game_id: int) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            r = conn.execute("SELECT * FROM nhl_player_games WHERE player_id = ? AND game_id = ?",
                             (int(player_id), int(game_id))).fetchone()
        return {**dict(r), "home": bool(r["home"])} if r else None

    def nhl_player_days(self) -> set[str]:
        with self.connect() as conn:
            return {r[0] for r in conn.execute("SELECT day FROM nhl_player_days")}

    def get_nhl_player_games(self, since_day: Optional[str] = None, teams: Optional[Sequence[str]] = None
                             ) -> list[dict[str, Any]]:
        """Spelarrader i datumordning, valfritt från `since_day` och för vissa lag."""
        sql, args = "SELECT * FROM nhl_player_games WHERE 1=1", []
        if since_day:
            sql, args = sql + " AND game_date >= ?", args + [since_day]
        if teams:
            sql += f" AND team IN ({', '.join('?' for _ in teams)})"
            args += list(teams)
        with self.connect() as conn:
            rows = conn.execute(sql + " ORDER BY game_date, game_id, player_id", args).fetchall()
        return [{**dict(r), "home": bool(r["home"])} for r in rows]

    def get_nba_game_team_stats(self, game_id: int) -> Optional[dict[int, tuple]]:
        """{team_id: (pace, ortg, drtg, possessions)} för en sparad match, None om den inte finns."""
        with self.connect() as conn:
            rows = conn.execute("SELECT team_id, pace, ortg, drtg, possessions FROM nba_game_team_stats "
                                "WHERE game_id = ?", (game_id,)).fetchall()
        return {r["team_id"]: (r["pace"], r["ortg"], r["drtg"], r["possessions"]) for r in rows} or None

    def save_nba_game_team_stats(self, game_id: int, rows: Mapping[int, tuple]) -> None:
        with self.connect() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO nba_game_team_stats (game_id, team_id, pace, ortg, drtg, possessions) "
                "VALUES (?, ?, ?, ?, ?, ?)", [(game_id, tid, *vals) for tid, vals in rows.items()])

    def upsert_nba_regression(self, season_id: int, tau2_ortg: float, sigma2_ortg: float, tau2_drtg: float,
                              sigma2_drtg: float, n_teams: int, mean_games: float, margin_sd: Optional[float] = None,
                              total_sd: Optional[float] = None, n_evaluated: Optional[int] = None,
                              sample_pace: Optional[float] = None, sample_ortg: Optional[float] = None) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO nba_regression (season_id, tau2_ortg, sigma2_ortg, tau2_drtg, sigma2_drtg, "
                "n_teams, mean_games, updated_at, margin_sd, total_sd, n_evaluated, sample_pace, sample_ortg) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (season_id, tau2_ortg, sigma2_ortg, tau2_drtg, sigma2_drtg, n_teams, mean_games, utc_now_iso(),
                 margin_sd, total_sd, n_evaluated, sample_pace, sample_ortg))

    def get_nba_regression(self, season_id: int) -> Optional[dict[str, float]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM nba_regression WHERE season_id = ?", (season_id,)).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------- odds cache
    def get_cached_odds(self, cache_key: str, ttl_minutes: int = 60) -> Optional[Any]:
        """Returnera cachad payload om den är yngre än ttl_minutes, annars None."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT json_payload, fetched_at FROM odds_cache WHERE cache_key = ?", (cache_key,)
            ).fetchone()
        if row is None:
            return None
        fetched = datetime.fromisoformat(row["fetched_at"])
        if datetime.now(timezone.utc) - fetched > timedelta(minutes=ttl_minutes):
            return None
        return json.loads(row["json_payload"])

    def set_cached_odds(self, cache_key: str, payload: Any) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO odds_cache (cache_key, json_payload, fetched_at) VALUES (?, ?, ?) "
                "ON CONFLICT(cache_key) DO UPDATE SET json_payload=excluded.json_payload, fetched_at=excluded.fetched_at",
                (cache_key, json.dumps(payload), utc_now_iso()),
            )

    # ------------------------------------------------------ analyzed_matches
    def insert_analyzed_match(
        self,
        *,
        match_id: str,
        sport: str,
        match_name: str,
        market: str,
        selection: str,
        odds: float,
        no_vig_prob: float,
        model_prob: float,
        edge_pct: float,
        stake_sek: float,
        status: str = "PENDING",
        key_factors: Optional[list[str]] = None,
        risk_flags: Optional[list[str]] = None,
        line: Optional[float] = None,
        pick: Optional[str] = None,
        bookmaker: Optional[str] = None,
        min_odds: Optional[float] = None,
        p_push: float = 0.0,
        is_shadow: bool = False,
        start_time: Optional[str] = None,
        analysis: Optional[dict[str, Any]] = None,
        shadow_reason: Optional[str] = None,
    ) -> bool:
        """Returnerar True om raden skapades, False om (match_id, market, selection) redan fanns."""
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO analyzed_matches (match_id, sport, match_name, market, selection, odds, "
                "no_vig_prob, model_prob, edge_pct, stake_sek, status, created_at, key_factors_json, risk_flags_json, "
                "line, pick, bookmaker, min_odds, p_push, is_shadow, start_time, analysis_json, shadow_reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (match_id, sport, match_name, market, selection, odds, no_vig_prob, model_prob,
                 edge_pct, stake_sek, status, utc_now_iso(),
                 json.dumps(key_factors or []), json.dumps(risk_flags or []),
                 line, pick, bookmaker, min_odds, p_push, 1 if is_shadow else 0, start_time,
                 json.dumps(analysis) if analysis is not None else None, shadow_reason),
            )
            return cur.rowcount == 1

    def promote_shadow_to_suggestion(
        self, *, match_id: str, market: str, selection: str, odds: float, no_vig_prob: float,
        model_prob: float, edge_pct: float, stake_sek: float, key_factors: list[str], risk_flags: list[str],
        bookmaker: Optional[str], min_odds: Optional[float], p_push: float, analysis: Optional[dict[str, Any]],
    ) -> bool:
        """Ett skuggspel (samma match/marknad/selection) har nu blivit ett riktigt PASS-beslut - samma
        rad blir ett förslag med de NYA värdena (UNIQUE(match_id, market, selection) tillåter inte
        två rader). Bara en rad som fortfarande är ett oavgjort skuggspel (status SHADOW) påverkas."""
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE analyzed_matches SET is_shadow = 0, status = 'SUGGESTED', odds = ?, no_vig_prob = ?, "
                "model_prob = ?, edge_pct = ?, stake_sek = ?, key_factors_json = ?, risk_flags_json = ?, "
                "bookmaker = ?, min_odds = ?, p_push = ?, analysis_json = ?, created_at = ?, shadow_reason = NULL "
                "WHERE match_id = ? AND market = ? AND selection = ? AND is_shadow = 1 AND status = 'SHADOW'",
                (odds, no_vig_prob, model_prob, edge_pct, stake_sek, json.dumps(key_factors), json.dumps(risk_flags),
                 bookmaker, min_odds, p_push, json.dumps(analysis) if analysis is not None else None, utc_now_iso(),
                 match_id, market, selection),
            )
            return cur.rowcount == 1

    def withdraw_suggestion(self, match_id: str, market: str, selection: str, reason: str) -> bool:
        """SUGGESTED -> WITHDRAWN (se src/agents/suggestion_review.py). Bara ett ännu inte taget förslag
        påverkas - ett taget spel (PENDING) eller avgjort rörs aldrig. True om raden ändrades."""
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE analyzed_matches SET status = 'WITHDRAWN', withdraw_reason = ? "
                "WHERE match_id = ? AND market = ? AND selection = ? AND status = 'SUGGESTED'",
                (reason, match_id, market, selection))
            return cur.rowcount == 1

    def set_engine(self, match_id: str, market: str, selection: str, engine: str) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE analyzed_matches SET engine = ? WHERE match_id = ? AND market = ? AND selection = ?",
                         (engine, match_id, market, selection))

    def get_bets_for_match(self, match_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            cur = conn.execute("SELECT * FROM analyzed_matches WHERE match_id = ?", (match_id,))
            return [dict(r) for r in cur.fetchall()]

    def get_match(self, match_id: str, market: str, selection: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            cur = conn.execute(
                "SELECT * FROM analyzed_matches WHERE match_id = ? AND market = ? AND selection = ?",
                (match_id, market, selection),
            )
            row = cur.fetchone()
            return dict(row) if row else None

    def confirm_suggested_match(
        self, match_id: str, market: str, selection: str, now: Optional[datetime] = None,
    ) -> bool:
        """SUGGESTED -> PENDING ("Ta spelet" bekräftad, se FAS: interface/overlay). Returnerar
        False utan att ändra något om raden inte finns, inte längre är SUGGESTED (t.ex. redan
        bekräftad, eller aldrig ett riktigt förslag) ELLER om matchen redan har startat (oddsen i
        förslaget gäller inte längre - ett spel efter start vore ett annat spel än det som
        analyserades). Gör det omöjligt att "ta" ett spel som bottens eget PASS-beslut inte föreslog."""
        now = now or datetime.now(timezone.utc)
        row = self.get_match(match_id, market, selection)
        if row is None or row["status"] != "SUGGESTED":
            return False
        if row.get("start_time"):
            start = parse_utc(row["start_time"])
            if start is None or start <= now:
                return False   # redan startad, eller oläsbar starttid - bekräfta inte på en gissning
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE analyzed_matches SET status = 'PENDING' "
                "WHERE match_id = ? AND market = ? AND selection = ? AND status = 'SUGGESTED'",
                (match_id, market, selection),
            )
            return cur.rowcount == 1

    def expire_stale_suggestions(self, now: Optional[datetime] = None) -> int:
        """SUGGESTED-förslag vars match redan startat utan att spelet togs -> EXPIRED (räknas aldrig
        som spel i bokföringen). Returnerar antal rader som ändrades."""
        now = now or datetime.now(timezone.utc)
        expired = 0
        for row in self.get_matches_by_status("SUGGESTED"):
            start = parse_utc(row.get("start_time"))
            if start is not None and start <= now:
                expired += self.update_match_result(row["match_id"], row["market"], row["selection"], "EXPIRED", None)
        return expired

    def update_match_result(
        self, match_id: str, market: str, selection: str, status: str, profit_sek: Optional[float]
    ) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE analyzed_matches SET status = ?, profit_sek = ? "
                "WHERE match_id = ? AND market = ? AND selection = ?",
                (status, profit_sek, match_id, market, selection),
            )
            return cur.rowcount == 1

    def upsert_line_snapshots(self, rows: Sequence[Mapping[str, Any]], now: Optional[datetime] = None) -> int:
        """Skriver/uppdaterar huvudlinjer. En rad vars match redan startat (eller som redan rättats)
        ändras aldrig - det sista värdet FÖRE start är det som utvärderas."""
        now = now or datetime.now(timezone.utc)
        payload = []
        for r in rows:
            start = parse_utc(r.get("start_time"))
            if start is not None and start <= now:
                continue
            payload.append((r["match_id"], r["sport"], r["market"], r["selection"], r.get("pick"), r.get("line"),
                            r["model_prob"], r["no_vig_prob"], r["odds"], r.get("start_time"), now.isoformat()))
        with self.connect() as conn:
            # Huvudlinjen kan flytta före start (-5.5 -> -6.5) - då är den gamla raden inaktuell och
            # skulle dubbelräkna matchen i model_vs_market (granskningsfynd). Bara OPEN-rader tas bort.
            conn.executemany(
                "DELETE FROM line_snapshots WHERE match_id = ? AND market = ? AND pick IS ? AND selection <> ? "
                "AND sport = ? AND status = 'OPEN'",      # per sport: '<props>_dk'-raderna är egna (2026-12-05)
                [(p[0], p[2], p[4], p[3], p[1]) for p in payload])
            conn.executemany(
                "INSERT INTO line_snapshots (match_id, sport, market, selection, pick, line, model_prob, no_vig_prob, "
                "odds, start_time, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(match_id, market, selection) DO UPDATE SET pick=excluded.pick, line=excluded.line, "
                "model_prob=excluded.model_prob, no_vig_prob=excluded.no_vig_prob, odds=excluded.odds, "
                "start_time=excluded.start_time, updated_at=excluded.updated_at WHERE line_snapshots.status = 'OPEN'",
                payload)
        return len(payload)

    def get_line_snapshots(self, status: Optional[str] = None, sport: Optional[str] = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM line_snapshots WHERE 1=1", []
        if status:
            sql, args = sql + " AND status = ?", args + [status]
        if sport:
            sql, args = sql + " AND sport = ?", args + [sport]
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def set_line_snapshot_status(self, match_id: str, market: str, selection: str, status: str) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE line_snapshots SET status = ? WHERE match_id = ? AND market = ? AND selection = ?",
                         (status, match_id, market, selection))

    def upsert_ref_quotes(self, rows: Sequence[Mapping[str, Any]], now: Optional[datetime] = None) -> int:
        """Referens-/Kambipriser. Första observationen behålls (first_*); senaste uppdateras bara FÖRE start."""
        now = now or datetime.now(timezone.utc)
        ts = now.isoformat()
        payload = []
        for r in rows:
            start = parse_utc(r.get("start_time"))
            if start is not None and start <= now:
                continue
            line = r.get("line")
            payload.append((r["match_id"], r["sport"], r["source"], r["market"], r["side"],
                            -999999 if line is None else round(float(line) * 1000), line, int(bool(r.get("is_main", True))),
                            r["odds"], r["fair_prob"], ts, r["odds"], r["fair_prob"], ts, r.get("src_open_odds"),
                            r.get("src_open_fair"), r.get("limit_amt"), r.get("book"), r.get("start_time")))
        with self.connect() as conn:
            conn.executemany(
                "INSERT INTO ref_quotes (match_id, sport, source, market, side, line_key, line, is_main, first_odds, "
                "first_fair, first_at, odds, fair_prob, updated_at, src_open_odds, src_open_fair, limit_amt, book, "
                "start_time) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(match_id, source, market, side, line_key) DO UPDATE SET odds=excluded.odds, "
                "fair_prob=excluded.fair_prob, updated_at=excluded.updated_at, is_main=excluded.is_main, "
                "src_open_odds=COALESCE(ref_quotes.src_open_odds, excluded.src_open_odds), "
                "src_open_fair=COALESCE(ref_quotes.src_open_fair, excluded.src_open_fair), "
                "limit_amt=excluded.limit_amt, book=excluded.book, start_time=excluded.start_time",
                payload)
        return len(payload)

    def get_ref_quotes(self, sport: Optional[str] = None, match_id: Optional[str] = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM ref_quotes WHERE 1=1", []
        if sport:
            sql, args = sql + " AND sport = ?", args + [sport]
        if match_id:
            sql, args = sql + " AND match_id = ?", args + [match_id]
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def upsert_ref_candidate(self, row: Mapping[str, Any], now: Optional[datetime] = None) -> bool:
        """Ny kandidat sparas med sitt första pris; en befintlig får bara max_value_pct höjt (före start)."""
        now = now or datetime.now(timezone.utc)
        start = parse_utc(row.get("start_time"))
        if start is not None and start <= now:
            return False
        line = row.get("line")
        key = -999999 if line is None else round(float(line) * 1000)
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO ref_candidates (match_id, sport, market, side, line_key, line, match_name, is_main, odds, "
                "book, ref_fair, sources_json, value_pct, max_value_pct, first_at, start_time) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(match_id, market, side, line_key) DO UPDATE SET "
                "max_value_pct=MAX(ref_candidates.max_value_pct, excluded.value_pct)",
                (row["match_id"], row["sport"], row["market"], row["side"], key, line, row.get("match_name"),
                 int(bool(row.get("is_main", True))), row["odds"], row.get("book"), row["ref_fair"],
                 row["sources_json"], row["value_pct"], row["value_pct"], now.isoformat(), row.get("start_time")))
            return cur.rowcount == 1

    def insert_engine_shadow(self, row: Mapping[str, Any], now: Optional[datetime] = None) -> bool:
        """Första spelbara beslutet per match och marknad (finns redan en rad ändras inget)."""
        now = now or datetime.now(timezone.utc)
        start = parse_utc(row.get("start_time"))
        if start is not None and start <= now:
            return False
        line = row.get("line")
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO engine_shadow (match_id, sport, market, side, line_key, line, odds, fair_prob, "
                "value_pct, is_main, first_at, start_time, strength, strength_parts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row["match_id"], row["sport"], row["market"], row["side"],
                 -999999 if line is None else round(float(line) * 1000), line, row["odds"], row["fair_prob"],
                 row["value_pct"], int(bool(row.get("is_main", True))), now.isoformat(), row.get("start_time"),
                 row.get("strength"), json.dumps(row["strength_parts"]) if row.get("strength_parts") else None))
            return cur.rowcount == 1

    def append_ref_track(self, rows: Sequence[Mapping[str, Any]], now: Optional[datetime] = None) -> int:
        """Lägger till ett prisspår-steg per linje, men bara om Kambi-odds eller Pinnacle-sannolikhet ändrats sedan
        förra raden (annars växer tabellen med ett oförändrat steg per körning). Före start."""
        now = now or datetime.now(timezone.utc)
        n = 0
        with self.connect() as conn:
            for r in rows:
                start = parse_utc(r.get("start_time"))
                if start is not None and start <= now:
                    continue
                line = r.get("line")
                key = (r["match_id"], r["market"], r["side"], -999999 if line is None else round(float(line) * 1000))
                last = conn.execute("SELECT kambi_odds, pin_fair FROM ref_track WHERE match_id=? AND market=? AND side=? "
                                    "AND line_key=? ORDER BY ts DESC LIMIT 1", key).fetchone()
                pf = r.get("pin_fair")
                if last is not None and abs(last[0] - r["kambi_odds"]) < 1e-9 and (
                        (last[1] is None and pf is None) or (last[1] is not None and pf is not None
                                                             and abs(last[1] - pf) < 5e-4)):
                    continue
                conn.execute("INSERT OR IGNORE INTO ref_track (match_id, sport, market, side, line_key, ts, kambi_odds, "
                             "pin_fair, cons_fair, start_time) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                             (key[0], r["sport"], key[1], key[2], key[3], now.isoformat(), r["kambi_odds"], pf, r["cons_fair"], r.get("start_time")))
                n += 1
        return n

    def get_ref_track(self, sport: Optional[str] = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM ref_track", []
        if sport:
            sql, args = sql + " WHERE sport = ?", [sport]
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql + " ORDER BY ts", args).fetchall()]

    def prune_ref_track(self, now: Optional[datetime] = None, keep_days: int = 21) -> int:
        now = now or datetime.now(timezone.utc)
        with self.connect() as conn:
            return conn.execute("DELETE FROM ref_track WHERE ts < ?", ((now - timedelta(days=keep_days)).isoformat(),)).rowcount

    def get_engine_shadow(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM engine_shadow").fetchall()]

    def get_ref_candidates(self, sport: Optional[str] = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM ref_candidates WHERE 1=1", []
        if sport:
            sql, args = sql + " AND sport = ?", args + [sport]
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]

    def get_untaken_to_grade(self) -> list[dict[str, Any]]:
        """Ej tagna (EXPIRED) och indragna (WITHDRAWN) förslag som ännu inte rättats."""
        with self.connect() as conn:
            cur = conn.execute("SELECT * FROM analyzed_matches WHERE is_shadow = 0 AND status IN ('EXPIRED', 'WITHDRAWN') "
                               "AND hypo_status IS NULL")
            return [dict(r) for r in cur.fetchall()]

    def set_hypothetical_result(self, match_id: str, market: str, selection: str, status: str,
                                profit_sek: float) -> bool:
        with self.connect() as conn:
            cur = conn.execute("UPDATE analyzed_matches SET hypo_status = ?, hypo_profit_sek = ? WHERE match_id = ? "
                               "AND market = ? AND selection = ? AND status IN ('EXPIRED', 'WITHDRAWN')",
                               (status, profit_sek, match_id, market, selection))
            return cur.rowcount == 1

    def get_suggestion_rows(self) -> list[dict[str, Any]]:
        """Alla riktiga förslag (inte skuggspel), oavsett status - underlag för Förslag-bokföringen."""
        with self.connect() as conn:
            cur = conn.execute("SELECT * FROM analyzed_matches WHERE is_shadow = 0 ORDER BY created_at")
            return [dict(r) for r in cur.fetchall()]

    def set_sheet_sync(self, match_id: str, market: str, selection: str, state: str) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE analyzed_matches SET sheet_sync = ? WHERE match_id = ? AND market = ? AND selection = ?",
                         (state, match_id, market, selection))

    def get_match_by_id(self, row_id: int) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM analyzed_matches WHERE id = ?", (int(row_id),)).fetchone()
            return dict(row) if row else None

    def get_props_rows_for_game(self, game_id: str, sport: str = "props") -> list[dict[str, Any]]:
        """Alla props-rader (spel + skuggspel) för en match - match_id = "<match>:<spelare>[:...]"."""
        with self.connect() as conn:
            cur = conn.execute("SELECT * FROM analyzed_matches WHERE sport = ? AND match_id LIKE ?",
                               (sport, f"{game_id}:%"))
            return [dict(r) for r in cur.fetchall()]

    def get_props_gamelog(self, cache_key: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM props_gamelog_cache WHERE cache_key = ?", (cache_key,)).fetchone()
            return dict(row) if row else None

    def save_props_gamelog(self, cache_key: str, games_json: str, fetched_at: str) -> None:
        with self.connect() as conn:
            conn.execute("INSERT INTO props_gamelog_cache (cache_key, games_json, fetched_at) VALUES (?, ?, ?) "
                         "ON CONFLICT(cache_key) DO UPDATE SET games_json = excluded.games_json, "
                         "fetched_at = excluded.fetched_at", (cache_key, games_json, fetched_at))

    def get_setting(self, key: str) -> Optional[str]:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_matches_by_status(self, status: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            cur = conn.execute("SELECT * FROM analyzed_matches WHERE status = ? ORDER BY created_at", (status,))
            return [dict(r) for r in cur.fetchall()]

    def get_recent_analyzed_matches(self, sport: Optional[str] = None, limit: int = 200) -> list[dict[str, Any]]:
        """Nyast-först, oavsett status (PENDING/WON/LOST/VOID) - för gränssnittets livescore+
        öppna-spel-vy (FAS: interface/overlay), inte för gradering (den har get_matches_by_status)."""
        with self.connect() as conn:
            if sport:
                cur = conn.execute(
                    "SELECT * FROM analyzed_matches WHERE sport = ? ORDER BY created_at DESC LIMIT ?",
                    (sport, limit),
                )
            else:
                cur = conn.execute("SELECT * FROM analyzed_matches ORDER BY created_at DESC LIMIT ?", (limit,))
            return [dict(r) for r in cur.fetchall()]
