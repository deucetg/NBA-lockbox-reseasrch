"""NBA LOCKBOX | Offline PBP Stats integration.
No network requests or production database writes.
Keep imported research data private.
"""

import argparse
import csv
import json
import re
import sqlite3
import unicodedata
import zipfile

from collections import defaultdict, Counter
from pathlib import Path


TEAMS = dict(zip(
    'ATL BOS BKN CHA CHI CLE DAL DEN DET GSW HOU IND LAC LAL MEM MIA MIL MIN NOP NYK OKC ORL PHI PHX POR SAC SAS TOR UTA WAS'.split(),
    'Atlanta Hawks|Boston Celtics|Brooklyn Nets|Charlotte Hornets|Chicago Bulls|Cleveland Cavaliers|Dallas Mavericks|Denver Nuggets|Detroit Pistons|Golden State Warriors|Houston Rockets|Indiana Pacers|LA Clippers|Los Angeles Lakers|Memphis Grizzlies|Miami Heat|Milwaukee Bucks|Minnesota Timberwolves|New Orleans Pelicans|New York Knicks|Oklahoma City Thunder|Orlando Magic|Philadelphia 76ers|Phoenix Suns|Portland Trail Blazers|Sacramento Kings|San Antonio Spurs|Toronto Raptors|Utah Jazz|Washington Wizards'.split('|')
))

ESPN_IDS = dict(zip(
    TEAMS,
    '1 2 17 30 4 5 6 7 8 9 10 11 12 13 29 14 15 16 3 18 25 19 20 21 22 23 24 28 26 27'.split()
))

ALIASES = {
    'bobbyportisjr': 'bobbyportis'
}


def norm(s):
    return re.sub(
        r'[^a-z0-9]',
        '',
        unicodedata.normalize(
            'NFKD', str(s)
        ).encode('ascii', 'ignore').decode().lower()
    )


def write_csv(path, rows, fields):
    with path.open(
        'w', newline='', encoding='utf-8'
    ) as f:
        w = csv.DictWriter(
            f,
            fieldnames=fields,
            extrasaction='ignore'
        )

        w.writeheader()
        w.writerows(rows)


def run(archive, source, out):

    out.mkdir(parents=True, exist_ok=True)

    target = out / 'pbpstats_sidecar.sqlite'
    temp = out / 'pbpstats_sidecar.tmp.sqlite'

    if temp.exists():
        temp.unlink()

    with (
        zipfile.ZipFile(archive) as z,
        sqlite3.connect(
            source.resolve().as_uri() + '?mode=ro',
            uri=True
        ) as espn,
        sqlite3.connect(temp) as db
    ):

        espn.row_factory = sqlite3.Row

        def load(name):
            return json.loads(
                z.read(name + '.json')
            )

        report = load('report')['validation']
        date = report['target_date']
        schedule = load('schedule')['results']

        if len({
            g['GameId'] for g in schedule
        }) != len(schedule):
            raise ValueError('Duplicate source games')

        espn_games = defaultdict(list)

        for g in espn.execute(
            'SELECT game_id, game_date, home_team, away_team FROM games'
        ):
            espn_games[
                (
                    g['game_date'],
                    g['home_team'],
                    g['away_team']
                )
            ].append(g['game_id'])

        cross = []
        games = {}
        teams = {}
        issues = []

        def issue(kind, key, reason):
            issues.append(dict(
                kind=kind,
                key=key,
                reason=reason
            ))

        # GAME ID CROSSWALK

        for g in schedule:

            gid = str(g['GameId'])

            key = (
                g['Date'].replace('-', ''),
                TEAMS.get(g['HomeTeamAbbreviation']),
                TEAMS.get(g['AwayTeamAbbreviation'])
            )

            matches = espn_games[key]

            eid = (
                matches[0]
                if len(matches) == 1
                else None
            )

            if eid:

                sums = {
                    str(r[0]): r[1]
                    for r in espn.execute(
                        '''
                        SELECT team_id, SUM(pts)
                        FROM player_boxscores
                        WHERE game_id=?
                        GROUP BY team_id
                        ''',
                        (eid,)
                    )
                }

                expected = {
                    ESPN_IDS[
                        g[side + 'TeamAbbreviation']
                    ]: g[side + 'Points']
                    for side in ('Home', 'Away')
                }

                if sums != expected:

                    issue(
                        'game_score',
                        gid,
                        'ESPN team scoring differs from PBP Stats'
                    )

                    eid = None

            cross.append(dict(
                nba_game_id=gid,
                espn_game_id=eid or '',
                game_date=g['Date'],
                status='MATCHED' if eid else 'UNMATCHED'
            ))

            if not eid:

                issue(
                    'game',
                    gid,
                    'No unique ESPN date/home/away match'
                )

                continue

            games[gid] = (g, eid)

            for side in ('Home', 'Away'):

                key = (
                    g['Date'],
                    str(g[side + 'TeamId'])
                )

                if key in teams:
                    raise ValueError(
                        'Duplicate team/date in schedule'
                    )

                teams[key] = (gid, eid, side, g)

        # CREATE SEPARATE ADVANCED DATABASE

        db.executescript('''
            CREATE TABLE game_crosswalk(
                nba_game_id TEXT PRIMARY KEY,
                espn_game_id TEXT UNIQUE,
                game_date TEXT
            );

            CREATE TABLE advanced_rows(
                dataset TEXT,
                nba_game_id TEXT,
                espn_game_id TEXT,
                game_date TEXT,
                nba_team_id TEXT,
                entity_id TEXT,
                espn_player_id TEXT,
                period TEXT,
                payload TEXT,

                PRIMARY KEY(
                    dataset,
                    nba_game_id,
                    nba_team_id,
                    entity_id,
                    period
                )
            );
        ''')

        db.executemany(
            'INSERT INTO game_crosswalk VALUES (?,?,?)',
            [
                (k, v[1], v[0]['Date'])
                for k, v in games.items()
            ]
        )

        def insert(
            kind,
            gid,
            eid,
            day,
            tid,
            r,
            period='FullGame',
            pid=None
        ):

            db.execute(
                '''
                INSERT INTO advanced_rows
                VALUES (?,?,?,?,?,?,?,?,?)
                ''',
                (
                    kind,
                    gid,
                    eid,
                    day,
                    tid,
                    str(r['EntityId']),
                    pid,
                    period,
                    json.dumps(
                        r,
                        separators=(',', ':'),
                        allow_nan=False
                    )
                )
            )

        boxcache = {}

        def boxes(eid):

            if eid not in boxcache:

                boxcache[eid] = [
                    dict(r)
                    for r in espn.execute(
                        '''
                        SELECT *
                        FROM player_boxscores
                        WHERE game_id=?
                        ''',
                        (eid,)
                    )
                ]

            return boxcache[eid]

        # PLAYER ID RECONCILIATION

        def player_match(r, eid, abbr):

            candidates = [
                b for b in boxes(eid)

                if str(b['team_id']) == ESPN_IDS[abbr]

                and norm(b['player_name']) == ALIASES.get(
                    norm(r['Name']),
                    norm(r['Name'])
                )

                and all(
                    b[k] == r.get(src, 0)

                    for k, src in [
                        ('pts', 'Points'),
                        ('reb', 'Rebounds'),
                        ('ast', 'Assists')
                    ]
                )
            ]

            return (
                candidates[0]
                if len(candidates) == 1
                else None
            )

        player_map = {}
        matched_daily = []
        counts = Counter()

        # DAILY ADVANCED STATISTICS

        for kind in ('Team', 'Opponent', 'Player'):

            rows = load(
                'daily_' + kind
            )['multi_row_table_data']

            seen = set()

            for r in rows:

                tid = str(r['TeamId'])
                entity = str(r['EntityId'])
                key = (tid, entity)

                if key in seen:
                    raise ValueError(
                        'Duplicate daily entity ' + str(key)
                    )

                seen.add(key)

                t = teams.get((date, tid))

                if not t or r.get('GamesPlayed') != 1:

                    issue(
                        'daily_' + kind,
                        str(key),
                        'Missing game or invalid daily scope'
                    )

                    continue

                gid, eid, side, g = t

                other = (
                    'Away' if side == 'Home'
                    else 'Home'
                )

                pid = None

                if kind == 'Player':

                    b = player_match(
                        r,
                        eid,
                        g[side + 'TeamAbbreviation']
                    )

                    if not b:

                        issue(
                            'daily_Player',
                            entity,
                            'No unique normalized name and P/R/A match'
                        )

                        continue

                    pid = str(b['player_id'])

                    player_map[(gid, entity)] = pid

                    matched_daily.append(dict(
                        game_date=date,
                        nba_game_id=gid,
                        espn_game_id=eid,
                        nba_player_id=entity,
                        espn_player_id=pid,
                        player_name=r['Name'],
                        nba_team_id=tid,
                        espn_team_id=b['team_id']
                    ))

                else:

                    s, o = (
                        (side, other)
                        if kind == 'Team'
                        else (other, side)
                    )

                    checks = {
                        'Points': g[s + 'Points'],
                        'OpponentPoints': g[o + 'Points'],
                        'OffPoss': g[s + 'Possessions'],
                        'DefPoss': g[o + 'Possessions']
                    }

                    if any(
                        r.get(k) != v
                        for k, v in checks.items()
                    ):

                        issue(
                            'daily_' + kind,
                            tid,
                            'Schedule points/possessions mismatch'
                        )

                        continue

                insert(
                    'daily_' + kind,
                    gid,
                    eid,
                    date,
                    tid,
                    r,
                    pid=pid
                )

                counts['daily_' + kind] += 1

        # GAME, QUARTER AND LINEUP INTELLIGENCE

        for name in sorted(z.namelist()):

            m = re.fullmatch(
                r'game_(\d+)_(Player|Lineup|LineupOpponent)\.json',
                name
            )

            if not m:
                continue

            gid, kind = m.groups()

            if gid not in games:

                issue(
                    'game_detail',
                    gid,
                    'Game crosswalk missing'
                )

                continue

            g, eid = games[gid]
            d = load(name[:-5])

            if d['date'][:10] != g['Date']:

                issue(
                    'game_detail',
                    gid,
                    'Date mismatch'
                )

                continue

            for side, periods in d['stats'].items():

                if str(
                    d[side.lower() + '_team_id']
                ) != str(g[side + 'TeamId']):

                    raise ValueError(
                        'Detail team mismatch'
                    )

                tid = str(g[side + 'TeamId'])

                full = {
                    str(r['EntityId']): r
                    for r in periods['FullGame']
                }

                verified = set()

                for ent, r in full.items():

                    mismatch = any(

                        sum(
                            q.get(k, 0)

                            for period, rr in periods.items()
                            if period != 'FullGame'

                            for q in rr
                            if str(q['EntityId']) == ent

                        ) != r.get(k, 0)

                        for k in (
                            'Points',
                            'Rebounds',
                            'Assists',
                            'FG2A',
                            'FG3A',
                            'OffPoss',
                            'DefPoss'
                        )
                    )

                    if mismatch:

                        issue(
                            'game_detail',
                            gid + ':' + ent,
                            'Quarter/full-game mismatch'
                        )

                        continue

                    if kind == 'Player':

                        # Team rebounds are not a player.

                        if ent == '0':
                            continue

                        b = player_match(
                            r,
                            eid,
                            g[side + 'TeamAbbreviation']
                        )

                        if not b:

                            issue(
                                'game_Player',
                                gid + ':' + ent,
                                'No unique name/PRA match'
                            )

                            continue

                        player_map[(gid, ent)] = str(
                            b['player_id']
                        )

                    verified.add(ent)

                for period, rr in periods.items():

                    for r in rr:

                        ent = str(r['EntityId'])

                        if ent not in verified:
                            continue

                        insert(
                            'game_' + kind,
                            gid,
                            eid,
                            g['Date'],
                            tid,
                            r,
                            period,
                            player_map.get((gid, ent))
                            if kind == 'Player'
                            else None
                        )

                        counts['game_' + kind] += 1

        db.commit()

        # PRIVATE RESEARCH EXPORTS

        for dataset in sorted(counts):

            flat = []

            for row in db.execute(
                '''
                SELECT
                    nba_game_id,
                    espn_game_id,
                    game_date,
                    nba_team_id,
                    entity_id,
                    espn_player_id,
                    period,
                    payload

                FROM advanced_rows
                WHERE dataset=?

                ORDER BY
                    game_date,
                    nba_game_id,
                    nba_team_id,
                    entity_id,
                    period
                ''',
                (dataset,)
            ):

                *meta, payload = row

                item = dict(zip(
                    (
                        'nba_game_id',
                        'espn_game_id',
                        'game_date',
                        'nba_team_id',
                        'nba_entity_id',
                        'espn_player_id',
                        'period'
                    ),
                    meta
                ))

                item.update(json.loads(payload))
                flat.append(item)

            fields = list(dict.fromkeys(
                k for r in flat for k in r
            ))

            if flat:

                write_csv(
                    out / (dataset + '.csv'),
                    flat,
                    fields
                )

        assert db.execute(
            'PRAGMA integrity_check'
        ).fetchone()[0] == 'ok'

    temp.replace(target)

    write_csv(
        out / 'game_crosswalk.csv',
        cross,
        [
            'nba_game_id',
            'espn_game_id',
            'game_date',
            'status'
        ]
    )

    write_csv(
        out / 'daily_player_crosswalk.csv',
        matched_daily,
        [
            'game_date',
            'nba_game_id',
            'espn_game_id',
            'nba_player_id',
            'espn_player_id',
            'player_name',
            'nba_team_id',
            'espn_team_id'
        ]
    )

    write_csv(
        out / 'unmatched.csv',
        issues,
        ['kind', 'key', 'reason']
    )

    status = dict(
        source='PBP Stats offline audit; ESPN read-only crosswalk',
        target_date=date,
        schedule_games=len(schedule),
        matched_games=len(games),
        counts=dict(counts),
        issues=len(issues),

        limitations=[
            'Single daily snapshot; two detailed games only.',
            'Game matching uses date, home/away teams and ESPN team score reconciliation.',
            'Player matching uses team, normalized name, one explicit alias and exact points/rebounds/assists.',
            'Lineup IDs remain NBA-native; no optical tracking inferred.',
            'No recurring collection or public redistribution.'
        ]
    )

    (out / 'pbpstats_status.json').write_text(
        json.dumps(status, indent=2) + '\n'
    )

    print(json.dumps(status, indent=2))


if __name__ == '__main__':

    p = argparse.ArgumentParser(
        description=__doc__
    )

    p.add_argument(
        '--audit',
        type=Path,
        required=True
    )

    p.add_argument(
        '--espn-db',
        type=Path,
        required=True
    )

    p.add_argument(
        '--out',
        type=Path,
        required=True
    )

    a = p.parse_args()

    run(
        a.audit,
        a.espn_db,
        a.out
    )
