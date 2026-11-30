"""LOCKBOX teammate impact: offline, read-only, descriptive splits."""

import argparse, csv, json, math, sqlite3, zipfile

from collections import defaultdict, Counter
from pathlib import Path
from urllib.parse import urlparse, parse_qs


WINDOWS = (2, 3, 5, 8, 12, 20, 'SEASON')

STATS = (
    'pts', 'reb', 'ast', 'oreb', 'dreb',
    'fga', 'fgm', 'three_pa', 'three_pm',
    'fta', 'turnovers'
)


def write(out, name, rows):

    fields = list(dict.fromkeys(
        k for r in rows for k in r
    )) or ['no_rows']

    with (out / (name + '.csv')).open(
        'w', newline='', encoding='utf-8'
    ) as f:

        w = csv.DictWriter(
            f,
            fieldnames=fields
        )

        w.writeheader()
        w.writerows(rows)


def minutes(v):

    try:

        if ':' in str(v):
            m, s = map(float, v.split(':'))
            v = m + s / 60

        v = float(v)

        return (
            v if math.isfinite(v) and v > 0
            else None
        )

    except (ValueError, TypeError):
        return None


def summary(rows):

    n = len(rows)

    m = sum(r['mins'] for r in rows)

    sums = {
        k: sum(r[k] for r in rows)
        for k in STATS
    }

    result = {
        'games': n,
        'minutes': m,
        'min_pg': m / n if n else None
    }

    for k in STATS:

        result[k + '_pg'] = (
            sums[k] / n if n else None
        )

        result[k + '_per36'] = (
            36 * sums[k] / m if m else None
        )

    for k, a, b in [

        (
            'efg_pct',
            100 * (
                sums['fgm']
                + .5 * sums['three_pm']
            ),
            sums['fga']
        ),

        (
            'ts_pct_est',
            100 * sums['pts'],
            2 * (
                sums['fga']
                + .44 * sums['fta']
            )
        )

    ]:

        result[k] = a / b if b else None

    return result


def run(dbpath, verified, audit, out, as_of):

    out.mkdir(
        parents=True,
        exist_ok=True
    )

    # USE VERIFIED ESPN GAME RECORDS ONLY

    with verified.open(newline='') as f:

        valid = {
            (r['game_id'], r['team_id']): r['game_date']

            for r in csv.DictReader(f)

            if r['game_date'] <= as_of
        }

    teams = defaultdict(
        lambda: defaultdict(dict)
    )

    names = {}

    with sqlite3.connect(
        dbpath.resolve().as_uri() + '?mode=ro',
        uri=True
    ) as db:

        db.row_factory = sqlite3.Row

        for row in db.execute(
            'SELECT * FROM player_boxscores'
        ):

            r = dict(row)

            t, g, p = map(
                str,
                (
                    r['team_id'],
                    r['game_id'],
                    r['player_id']
                )
            )

            if (g, t) not in valid:
                continue

            r['mins'] = minutes(r['minutes'])
            r['date'] = valid[g, t]

            teams[t][g][p] = r

            names[t, p] = r['player_name']

    # TEAMMATE APPEARANCE COMPARISONS

    splits = []

    for t, games in teams.items():

        order = sorted(
            games,
            key=lambda g: (valid[g, t], g)
        )

        appearances = defaultdict(list)

        for g in order:

            for p, r in games[g].items():

                if r['mins'] is not None:
                    appearances[p].append(g)

        for anchor, ag in appearances.items():

            # Only infer nonappearance inside
            # the observed same-team span.

            lo = order.index(ag[0])
            hi = order.index(ag[-1])

            span = set(order[lo:hi + 1])

            for target, tg in appearances.items():

                if target == anchor:
                    continue

                eligible = [
                    g for g in tg
                    if g in span
                ]

                for window in WINDOWS:

                    # Anchor each window on target
                    # appearances, not each split.

                    batch = (
                        eligible
                        if window == 'SEASON'
                        else eligible[-window:]
                    )

                    if not batch:
                        continue

                    played = []
                    missing = []
                    unknown = 0

                    for g in batch:

                        r = games[g][target]
                        a = games[g].get(anchor)

                        if any(
                            r[k] is None
                            for k in STATS
                        ):

                            unknown += 1

                        elif a is None:

                            missing.append(r)

                        elif a['mins'] is not None:

                            played.append(r)

                        else:

                            # ESPN zero/unknown minutes
                            # can include actual plays.

                            unknown += 1

                    x = summary(played)
                    y = summary(missing)

                    if not x['games'] or not y['games']:
                        continue

                    complete = (
                        window == 'SEASON'
                        or len(batch) == window
                    )

                    supported = (

                        complete

                        and min(
                            x['games'],
                            y['games']
                        ) >= 3

                        and min(
                            x['minutes'],
                            y['minutes']
                        ) >= 60
                    )

                    r = dict(

                        team_id=t,

                        anchor_id=anchor,
                        anchor_name=names[t, anchor],

                        player_id=target,
                        player_name=names[t, target],

                        window=window,

                        first_date=valid[batch[0], t],
                        last_date=valid[batch[-1], t],

                        window_n=len(batch),

                        complete=complete,

                        unknown_games=unknown,

                        evidence=(
                            'SUPPORTED_DESCRIPTIVE'
                            if supported
                            else 'SMALL_SAMPLE'
                        ),

                        source=(
                            'ESPN: same-team game appearance, '
                            'not court ON/OFF'
                        )
                    )

                    for k in x:

                        r['with_' + k] = x[k]

                        r['without_' + k] = y[k]

                        r['without_minus_with_' + k] = (

                            y[k] - x[k]

                            if x[k] is not None
                            and y[k] is not None

                            else None
                        )

                    splits.append(r)

    # PBP STATS ACTUAL COURT ON/OFF
    # Existing audit only; no new requests.

    onoff = []

    with zipfile.ZipFile(audit) as z:

        report = json.loads(
            z.read('report.json')
        )

        schedule = json.loads(
            z.read('schedule.json')
        )['results']

        latest = max(
            g['Date'][:10]
            for g in schedule
        )

        if latest.replace('-', '') > as_of:

            raise ValueError(
                'ON/OFF snapshot extends beyond requested date'
            )

        meta = next(

            t for t in report['tests']

            if t['test'] == 'player_on_off'
        )

        query = parse_qs(
            urlparse(meta['url']).query
        )

        p = json.loads(
            z.read('player_on_off.json')
        )

        label = next(

            h['label']

            for h in p['headers']

            if h['field'] == 'MinutesOn'
        )

        anchor = label.removeprefix(
            'Minutes with '
        )

        seen = set()

        for metric, rows in p['results'].items():

            for r in rows:

                key = (metric, r['Name'])

                if key in seen:
                    raise ValueError(
                        'Duplicate ON/OFF row'
                    )

                seen.add(key)

                a, b, d = map(
                    float,
                    (
                        r['On'],
                        r['Off'],
                        r['On-Off']
                    )
                )

                m, n = map(
                    float,
                    (
                        r['MinutesOn'],
                        r['MinutesOff']
                    )
                )

                if (
                    not all(
                        map(
                            math.isfinite,
                            (a, b, d, m, n)
                        )
                    )

                    or min(m, n) < 0

                    or abs(a - b - d) > .0011
                ):

                    raise ValueError(
                        'Invalid ON/OFF values'
                    )

                onoff.append(dict(

                    nba_team_id=query['TeamId'][0],

                    nba_anchor_id=query['PlayerId'][0],

                    anchor_name=anchor,

                    player_name=r['Name'],

                    metric=metric,

                    on=a if m else None,

                    off=b if n else None,

                    off_minus_on=(
                        b - a
                        if m and n
                        else None
                    ),

                    minutes_on=m,
                    minutes_off=n,

                    evidence=(

                        'MINUTES_SCREEN_PASS'

                        if min(m, n) >= 60

                        else 'LOW_OR_ZERO_MINUTES'
                    ),

                    season=query['Season'][0],

                    snapshot_through=latest,

                    source=(
                        'PBP Stats: actual court ON/OFF; '
                        'native units'
                    )
                ))

    # PRIVATE RESEARCH EXPORTS

    write(
        out,
        'teammate_game_splits',
        splits
    )

    write(
        out,
        'teammate_court_onoff',
        onoff
    )

    status = dict(

        as_of=as_of,

        teams=len(teams),

        verified_team_games=len(valid),

        game_split_rows=len(splits),

        supported_rows=sum(

            r['evidence'] == 'SUPPORTED_DESCRIPTIVE'

            for r in splits
        ),

        court_rows=len(onoff),

        court_metrics=len({
            r['metric']
            for r in onoff
        }),

        court_supported_rows=sum(

            r['evidence'] == 'MINUTES_SCREEN_PASS'

            for r in onoff
        ),

        limitations=[

            'No appearance is not confirmed injury; only inside observed same-team appearance span.',

            'Zero/unknown minutes excluded from comparisons; windows use verified games and may omit actual recent games.',

            'Game splits are not actual court ON/OFF or causal effects; per36 is volume, not usage.',

            'PBP Stats ON/OFF is one anchor query only, source units preserved; minutes screen is not statistical significance.',

            'No network collection or public data exports.'
        ]
    )

    (
        out / 'teammate_status.json'
    ).write_text(
        json.dumps(status, indent=2) + '\n'
    )

    print(
        json.dumps(status, indent=2)
    )


if __name__ == '__main__':

    p = argparse.ArgumentParser(
        description=__doc__
    )

    for k in (
        'espn-db',
        'verified',
        'audit',
        'out'
    ):

        p.add_argument(
            '--' + k,
            type=Path,
            required=True
        )

    p.add_argument(
        '--as-of',
        required=True
    )

    a = p.parse_args()

    run(
        a.espn_db,
        a.verified,
        a.audit,
        a.out,
        a.as_of
    )
