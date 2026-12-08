"""Stores extracted stats in the tracker's own data folder (separate from the game's save folder)."""
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


DERIVED_STATS = {"provinces_gained", "provinces_lost", "ducats_earned", "loans_taken", "loans_repaid"}


def precise(date):
    """'1444.11.11' -> fractional year 1444.84 (EU4 dates are not zero-padded, so parse numbers)."""
    y, m, d = (int(p) for p in date.split("."))
    return y + (m - 1) / 12 + (d - 1) / 365


def default_data_dir():
    base = os.environ.get("APPDATA")
    root = Path(base) if base else Path.home() / ".local" / "share"
    path = root / "PDXTracker"
    path.mkdir(parents=True, exist_ok=True)
    return path


SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
    campaign_id TEXT PRIMARY KEY,
    name        TEXT,
    player_tag  TEXT,
    first_seen  TEXT
);
CREATE TABLE IF NOT EXISTS ownership (
    campaign_id TEXT NOT NULL,
    game_date   TEXT NOT NULL,
    owners      TEXT NOT NULL,
    PRIMARY KEY (campaign_id, game_date)
);
CREATE TABLE IF NOT EXISTS loans (
    campaign_id TEXT NOT NULL,
    game_date   TEXT NOT NULL,
    loans       TEXT NOT NULL,      -- JSON: loan id -> amount
    PRIMARY KEY (campaign_id, game_date)
);
CREATE TABLE IF NOT EXISTS transfers (
    campaign_id TEXT NOT NULL,
    game_date   TEXT NOT NULL,     -- date of the save that first showed the change
    province_id TEXT NOT NULL,
    from_owner  TEXT,
    to_owner    TEXT,
    PRIMARY KEY (campaign_id, game_date, province_id)
);
CREATE TABLE IF NOT EXISTS wars (
    campaign_id TEXT NOT NULL,
    war_id      TEXT NOT NULL,      -- name|start date
    name        TEXT,
    start       TEXT,
    end         TEXT,               -- NULL while ongoing
    attackers   TEXT,               -- JSON list of tags
    defenders   TEXT,               -- JSON list of tags
    PRIMARY KEY (campaign_id, war_id)
);
CREATE TABLE IF NOT EXISTS merge_dismissed (
    campaign_a TEXT NOT NULL,
    campaign_b TEXT NOT NULL,
    PRIMARY KEY (campaign_a, campaign_b)
);
CREATE TABLE IF NOT EXISTS snapshots (
    campaign_id TEXT NOT NULL,
    game_date   TEXT NOT NULL,
    game_year   INTEGER NOT NULL,
    player_tag  TEXT,
    real_first_seen TEXT NOT NULL,
    stats       TEXT NOT NULL,
    PRIMARY KEY (campaign_id, game_date)
);
"""


class Archive:
    def __init__(self, data_dir=None):
        self.path = Path(data_dir) if data_dir else default_data_dir()
        self.db = sqlite3.connect(self.path / "tracker.db", timeout=30)
        self.db.executescript(SCHEMA)
        for column in ("in_average INTEGER DEFAULT 1",):
            try:  # add columns to archives created before they existed
                self.db.execute(f"ALTER TABLE campaigns ADD COLUMN {column}")
                self.db.commit()
            except sqlite3.OperationalError:
                pass

    def save_snapshot(self, snap):
        """Store one snapshot. Returns True if new, False if already archived."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.db.execute(
            "INSERT OR IGNORE INTO campaigns (campaign_id, name, player_tag, first_seen) VALUES (?,?,?,?)",
            (snap.campaign_id, snap.player_tag, snap.player_tag, now),
        )
        cur = self.db.execute(
            "INSERT OR IGNORE INTO snapshots "
            "(campaign_id, game_date, game_year, player_tag, real_first_seen, stats) VALUES (?,?,?,?,?,?)",
            (snap.campaign_id, snap.game_date, int(snap.game_date.split(".")[0]),
             snap.player_tag, now, json.dumps(snap.stats)),
        )
        self._record_wars(snap)
        if cur.rowcount == 1:
            self._record_ownership(snap)
            self.db.execute("INSERT OR REPLACE INTO loans VALUES (?,?,?)",
                            (snap.campaign_id, snap.game_date, json.dumps(snap.loans)))
            self.db.commit()
            return True
        # Already archived: add any stats it was missing (e.g. wars added in a later version).
        row = self.db.execute(
            "SELECT stats FROM snapshots WHERE campaign_id=? AND game_date=?",
            (snap.campaign_id, snap.game_date)).fetchone()
        old = json.loads(row[0])
        missing = {k: v for k, v in snap.stats.items() if k not in old}
        if missing:
            old.update(missing)
            self.db.execute("UPDATE snapshots SET stats=? WHERE campaign_id=? AND game_date=?",
                            (json.dumps(old), snap.campaign_id, snap.game_date))
        self.db.commit()  # always commit, so no write lock is left open
        return False

    def combined_real(self, stat, campaign_ids):
        """Total of a stat across campaigns, in real time.

        At each save seen, the total is the sum of every selected campaign's latest value so far.
        Campaigns that have not been saved yet contribute nothing.
        """
        events = []
        for cid in campaign_ids:
            for ts, value in self.series_real(cid, stat):
                events.append((ts, cid, value))
        events.sort(key=lambda e: e[0])
        latest, out = {}, []
        for ts, cid, value in events:
            latest[cid] = value
            out.append((ts, sum(latest.values())))
        return out

    def _record_wars(self, snap):
        """Keep the latest known record of each war (a later save shows how a war ended)."""
        for w in snap.wars:
            self.db.execute(
                "INSERT OR REPLACE INTO wars VALUES (?,?,?,?,?,?,?)",
                (snap.campaign_id, f"{w['name']}|{w['start']}", w["name"], w["start"], w["end"],
                 json.dumps(w["attackers"]), json.dumps(w["defenders"])))

    def war_breakdown(self, campaign_id):
        """Provinces gained and lost per war, attributed to the enemy each province changed hands with."""
        player = self.db.execute("SELECT player_tag FROM campaigns WHERE campaign_id=?",
                                 (campaign_id,)).fetchone()[0]
        wars = [dict(id=wid, name=n, start=s, end=e, attackers=json.loads(a), defenders=json.loads(d))
                for wid, n, s, e, a, d in self.db.execute(
                    "SELECT war_id, name, start, end, attackers, defenders FROM wars WHERE campaign_id=?",
                    (campaign_id,)).fetchall()]
        snap_dates = sorted({r[0] for r in self.db.execute(
            "SELECT game_date FROM snapshots WHERE campaign_id=?", (campaign_id,)).fetchall()}, key=precise)
        prev_of = {d: (snap_dates[i - 1] if i else None) for i, d in enumerate(snap_dates)}
        moves = self.db.execute(
            "SELECT game_date, from_owner, to_owner FROM transfers WHERE campaign_id=?",
            (campaign_id,)).fetchall()

        counts = {w["id"]: {"gained": 0, "lost": 0, "enemies": set()} for w in wars}
        unattributed = {"gained": 0, "lost": 0}
        for date, frm, to in sorted(moves, key=lambda m: precise(m[0])):
            gained = (to == player)
            enemy = frm if gained else to
            kind = "gained" if gained else "lost"
            prev = prev_of.get(date)
            best = None
            for w in wars:
                if not w["start"]:
                    continue
                if player in w["attackers"] and enemy in w["defenders"]:
                    pass
                elif player in w["defenders"] and enemy in w["attackers"]:
                    pass
                else:
                    continue
                overlaps = precise(w["start"]) <= precise(date) and (
                    w["end"] is None or prev is None or precise(w["end"]) > precise(prev))
                if overlaps and (best is None or precise(w["start"]) > precise(best["start"])):
                    best = w
            if best:
                counts[best["id"]][kind] += 1
                counts[best["id"]]["enemies"].add(enemy)
            else:
                unattributed[kind] += 1

        rows = []
        for w in sorted(wars, key=lambda w: precise(w["start"]), reverse=True):
            side = "attacker" if player in w["attackers"] else "defender"
            enemies = w["defenders"] if side == "attacker" else w["attackers"]
            c = counts[w["id"]]
            rows.append({"name": w["name"], "start": w["start"], "end": w["end"],
                         "status": "ongoing" if w["end"] is None else "ended", "side": side,
                         "enemies": enemies, "gained": c["gained"], "lost": c["lost"]})
        return rows, unattributed

    def _record_ownership(self, snap):
        """Store this save's province owners and the player's gains/losses since the previous save."""
        if not snap.owners:
            return
        prev = self.db.execute(
            "SELECT game_date, owners FROM ownership WHERE campaign_id=? AND game_date<? "
            "ORDER BY game_date DESC", (snap.campaign_id, snap.game_date)).fetchall()
        later = self.db.execute(
            "SELECT 1 FROM ownership WHERE campaign_id=? AND game_date>? LIMIT 1",
            (snap.campaign_id, snap.game_date)).fetchone()
        self.db.execute("INSERT INTO ownership VALUES (?,?,?)",
                        (snap.campaign_id, snap.game_date, json.dumps(snap.owners)))
        # Only compare with the previous save when saves arrive in order.
        if prev and not later:
            prev_owners = json.loads(prev[0][1])
            player = snap.player_tag
            for pid, new in snap.owners.items():
                old = prev_owners.get(pid)
                if old != new and (old == player or new == player):
                    self.db.execute(
                        "INSERT OR REPLACE INTO transfers VALUES (?,?,?,?,?)",
                        (snap.campaign_id, snap.game_date, pid, old, new))

    def _transfer_totals(self, campaign_id, player_tag):
        """For each snapshot (in date order): cumulative provinces gained and lost by the player so far."""
        snaps = self.db.execute(
            "SELECT game_date FROM snapshots WHERE campaign_id=? ORDER BY game_date", (campaign_id,)).fetchall()
        moves = self.db.execute(
            "SELECT game_date, from_owner, to_owner FROM transfers WHERE campaign_id=?", (campaign_id,)).fetchall()
        out = []
        for (date,) in snaps:
            gained = sum(1 for d, f, t in moves if t == player_tag and precise(d) <= precise(date))
            lost = sum(1 for d, f, t in moves if f == player_tag and precise(d) <= precise(date))
            out.append((date, gained, lost))
        return out

    def rename_campaign(self, campaign_id, name):
        self.db.execute("UPDATE campaigns SET name=? WHERE campaign_id=?", (name, campaign_id))
        self.db.commit()

    def merge_campaigns(self, old_id, new_id):
        """Move all of old_id's saves into new_id (for one game that was split into two campaign IDs)."""
        if old_id == new_id:
            return
        self.db.execute("UPDATE OR IGNORE snapshots SET campaign_id=? WHERE campaign_id=?", (new_id, old_id))
        self.db.execute("DELETE FROM snapshots WHERE campaign_id=?", (old_id,))
        self.db.execute("UPDATE OR IGNORE ownership SET campaign_id=? WHERE campaign_id=?", (new_id, old_id))
        self.db.execute("UPDATE OR IGNORE loans SET campaign_id=? WHERE campaign_id=?", (new_id, old_id))
        self.db.execute("DELETE FROM loans WHERE campaign_id=?", (old_id,))
        self.db.execute("DELETE FROM ownership WHERE campaign_id=?", (old_id,))
        self.db.execute("DELETE FROM transfers WHERE campaign_id=?", (old_id,))
        self.db.execute("DELETE FROM campaigns WHERE campaign_id=?", (old_id,))
        self._rebuild_transfers(new_id)
        self.db.commit()

    def _ownership_rows(self, campaign_id):
        """(game_date, owners dict, real first-seen) for every save that has an ownership map."""
        rows = self.db.execute(
            "SELECT o.game_date, o.owners, s.real_first_seen FROM ownership o "
            "JOIN snapshots s ON s.campaign_id=o.campaign_id AND s.game_date=o.game_date "
            "WHERE o.campaign_id=?", (campaign_id,)).fetchall()
        return [(d, json.loads(o), r) for d, o, r in rows]

    def dismiss_merge(self, a, b):
        self.db.execute("INSERT OR IGNORE INTO merge_dismissed VALUES (?,?)", (a, b))
        self.db.execute("INSERT OR IGNORE INTO merge_dismissed VALUES (?,?)", (b, a))
        self.db.commit()

    def merge_candidates(self, min_common=50, min_similarity=0.9, max_gap_years=1.0):
        """Pairs of campaigns that look like the same game at different save points.

        Same nation, and some save from each has province owners that mostly agree
        (within max_gap_years of each other). Returns dicts, newest first.
        """
        camps = self.campaigns_full()
        dismissed = set(self.db.execute("SELECT campaign_a, campaign_b FROM merge_dismissed").fetchall())
        names = {cid: name for cid, name, _, _ in camps}
        rows = {cid: self._ownership_rows(cid) for cid, *_ in camps}
        out = []
        for i, (ca, _, ta, _) in enumerate(camps):
            for cb, _, tb, _ in camps[i + 1:]:
                if ta != tb or (ca, cb) in dismissed or not rows[ca] or not rows[cb]:
                    continue
                best = None
                for da, oa, ra in rows[ca]:
                    for db, ob, rb in rows[cb]:
                        gap = abs(precise(da) - precise(db))
                        if gap > max_gap_years:
                            continue
                        common = [p for p in oa if p in ob]
                        if len(common) < min_common:
                            continue
                        sim = sum(1 for p in common if oa[p] == ob[p]) / len(common)
                        if sim >= min_similarity and (best is None or (sim, -gap) > (best[0], -best[1])):
                            best = (sim, gap, da, db, ra, rb)
                if best is None:
                    continue
                sim, gap, da, db, ra, rb = best
                # Newer campaign (the one whose save was seen most recently) becomes the target.
                a_newer = max(r for d, o, r in rows[ca] if d == da) >= max(r for d, o, r in rows[cb] if d == db)
                target, source = (ca, cb) if a_newer else (cb, ca)
                out.append({
                    "source": source, "target": target,
                    "source_name": names[source], "target_name": names[target],
                    "similarity": sim, "source_date": da if source == ca else db,
                    "target_date": db if target == cb else da,
                    "real_seen": max(ra, rb)[:10],
                })
        out.sort(key=lambda c: c["real_seen"], reverse=True)
        return out

    def _rebuild_transfers(self, campaign_id):
        """Recompute gains/losses for a campaign from its ownership maps, in date order."""
        self.db.execute("DELETE FROM transfers WHERE campaign_id=?", (campaign_id,))
        player = self.db.execute("SELECT player_tag FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()[0]
        rows = sorted(self.db.execute("SELECT game_date, owners FROM ownership WHERE campaign_id=?",
                                      (campaign_id,)).fetchall(), key=lambda r: precise(r[0]))
        prev = None
        for date, raw in rows:
            owners = json.loads(raw)
            if prev is not None:
                for pid, new in owners.items():
                    old = prev.get(pid)
                    if old != new and (old == player or new == player):
                        self.db.execute("INSERT OR REPLACE INTO transfers VALUES (?,?,?,?,?)",
                                        (campaign_id, date, pid, old, new))
            prev = owners

    def set_in_average(self, campaign_id, flag):
        self.db.execute("UPDATE campaigns SET in_average=? WHERE campaign_id=?", (1 if flag else 0, campaign_id))
        self.db.commit()

    def campaigns(self):
        """(campaign_id, name, player_tag) for every campaign."""
        return self.db.execute(
            "SELECT campaign_id, COALESCE(name, player_tag), player_tag FROM campaigns ORDER BY first_seen").fetchall()

    def campaigns_full(self):
        """(campaign_id, name, player_tag, in_average) for every campaign."""
        return self.db.execute(
            "SELECT campaign_id, COALESCE(name, player_tag), player_tag, COALESCE(in_average,1) "
            "FROM campaigns ORDER BY first_seen").fetchall()

    def find_campaign(self, prefix):
        rows = self.db.execute(
            "SELECT campaign_id FROM campaigns WHERE campaign_id LIKE ?", (prefix + "%",)).fetchall()
        if len(rows) != 1:
            raise ValueError(f"'{prefix}' matches {len(rows)} campaigns; use more characters")
        return rows[0][0]

    def precise_series(self, campaign_id, stat):
        """(fractional game year, value) pairs, e.g. 1444.11.11 -> 1444.84."""
        if stat in DERIVED_STATS:
            return [(precise(d), v) for d, _, v in self._derived(campaign_id, stat)]
        rows = self.db.execute(
            "SELECT game_date, stats FROM snapshots WHERE campaign_id=? ORDER BY game_date",
            (campaign_id,)).fetchall()
        out = []
        for date, raw in rows:
            v = json.loads(raw).get(stat)
            if v is None:
                continue
            y, m, d = (int(p) for p in date.split("."))
            out.append((y + (m - 1) / 12 + (d - 1) / 365, v))
        return out

    def _income_series(self, campaign_id):
        """Cumulative ducats earned, per save: (game_date, real_first_seen, total, estimated).

        Each save holds this year's income so far (income_ytd) and last year's full total
        (income_last_year). A completed year's total comes from the first save taken in the following year.
        If no save exists in the following year, the last saved figure for that year is used and flagged.
        """
        rows = self.db.execute(
            "SELECT game_date, real_first_seen, stats FROM snapshots WHERE campaign_id=?",
            (campaign_id,)).fetchall()
        rows = sorted(((d, r, json.loads(s)) for d, r, s in rows), key=lambda x: precise(x[0]))
        full, last_ytd, start_year = {}, {}, None
        for date, _, st in rows:
            year = int(date.split(".")[0])
            start_year = year if start_year is None else min(start_year, year)
            if st.get("income_last_year") is not None:
                full.setdefault(year - 1, st["income_last_year"])
            if st.get("income_ytd") is not None:
                last_ytd[year] = st["income_ytd"]
        # Start from the earliest year we have any figure for. Years before that are not in the archive.
        first_year = min([start_year] + list(full.keys()))
        out = []
        for date, real, st in rows:
            year = int(date.split(".")[0])
            total, estimated = 0.0, False
            for y in range(first_year, year):
                if y in full:
                    total += full[y]
                elif y in last_ytd:
                    total += last_ytd[y]
                    estimated = True
            total += st.get("income_ytd") or 0.0
            out.append((date, real, round(total, 1), estimated))
        return out

    def _loan_totals(self, campaign_id):
        """Cumulative ducats taken and repaid per save: (game_date, real_first_seen, taken, repaid).

        A loan id that appears since the previous save was taken; one that disappears was repaid
        (or expired). Loans taken and repaid between two saves are not visible.
        """
        real = dict(self.db.execute(
            "SELECT game_date, real_first_seen FROM snapshots WHERE campaign_id=?", (campaign_id,)).fetchall())
        rows = self.db.execute(
            "SELECT game_date, loans FROM loans WHERE campaign_id=?", (campaign_id,)).fetchall()
        rows = sorted(((d, json.loads(l)) for d, l in rows), key=lambda r: precise(r[0]))
        taken = repaid = 0.0
        prev, out = None, []
        for date, cur in rows:
            if prev is not None:
                taken += sum(v for k, v in cur.items() if k not in prev)
                repaid += sum(v for k, v in prev.items() if k not in cur)
            prev = cur
            out.append((date, real.get(date), round(taken, 1), round(repaid, 1)))
        return out

    def _derived(self, campaign_id, stat):
        """Per-snapshot values for stats computed from province transfers: (game_date, real_first_seen, value)."""
        if stat == "ducats_earned":
            return [(d, r, t) for d, r, t, _ in self._income_series(campaign_id)]
        if stat in ("loans_taken", "loans_repaid"):
            idx = 2 if stat == "loans_taken" else 3
            return [(row[0], row[1], row[idx]) for row in self._loan_totals(campaign_id)]
        player = self.db.execute("SELECT player_tag FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()[0]
        real = dict(self.db.execute(
            "SELECT game_date, real_first_seen FROM snapshots WHERE campaign_id=?", (campaign_id,)).fetchall())
        out = []
        for date, gained, lost in self._transfer_totals(campaign_id, player):
            value = gained if stat == "provinces_gained" else lost
            out.append((date, real.get(date), value))
        return out

    def series(self, campaign_id, stat):
        """(game_year, value) pairs for one campaign and stat, ordered by game date."""
        if stat in DERIVED_STATS:
            return [(int(d.split(".")[0]), v) for d, _, v in self._derived(campaign_id, stat)]
        rows = self.db.execute(
            "SELECT game_year, stats FROM snapshots WHERE campaign_id=? ORDER BY game_date",
            (campaign_id,)).fetchall()
        out = []
        for year, raw in rows:
            v = json.loads(raw).get(stat)
            if v is not None:
                out.append((year, v))
        return out

    def series_real(self, campaign_id, stat):
        """(real first-seen ISO timestamp, value) pairs for one campaign and stat."""
        if stat in DERIVED_STATS:
            return [(r, v) for _, r, v in self._derived(campaign_id, stat) if r]
        rows = self.db.execute(
            "SELECT real_first_seen, stats FROM snapshots WHERE campaign_id=? ORDER BY real_first_seen",
            (campaign_id,)).fetchall()
        out = []
        for ts, raw in rows:
            v = json.loads(raw).get(stat)
            if v is not None:
                out.append((ts, v))
        return out
