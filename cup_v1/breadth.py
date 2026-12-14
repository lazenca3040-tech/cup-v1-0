"""Point-in-time universe and breadth calculations."""
from array import array
from collections import defaultdict, deque
from dataclasses import dataclass


BENCHMARK = '2330'


LOOKBACK = 60


@dataclass
class History:
    name: str
    market: str | None
    opened: array
    closed: array
    turnover_proxy: array


def rank_week(prices, idx):
    benchmark = prices[BENCHMARK].closed
    lookback = idx - LOOKBACK
    benchmark_return = benchmark[idx] / benchmark[lookback] - 1.0
    left, selected, other, counts = 0, [], [], defaultdict(int)
    for code, history in prices.items():
        if code == BENCHMARK:
            continue
        previous, current = history.closed[lookback], history.closed[idx]
        if not previous or not current:
            left += 1
            continue
        cumulative = current / previous - 1.0
        counts[history.market or 'unknown'] += 1
        if cumulative > 0 and cumulative > benchmark_return:
            selected.append((code, cumulative - benchmark_return))
        else:
            other.append(code)
    selected.sort(key=lambda item: (-item[1], item[0]))
    return benchmark_return, [code for code, _ in selected], other, dict(counts), left


WINDOWS = (20, 60)


def close_breadth(days, prices, weeks):
    """Measurements at day t use prices, and a weekly roster, through t only."""
    by_date = {week['cutoff']: week for week in weeks}
    cutoffs, sizes, rosters = [], [], []
    roster, cutoff = frozenset(), None
    for day in days:
        if day in by_date:
            cutoff = day
            roster = frozenset(by_date[day]['candidates'])
        cutoffs.append(cutoff)
        sizes.append(len(roster))
        rosters.append(roster)
    n = len(days)
    counts = {universe: {f'{kind}{length}': [0] * n for kind in ('valid', 'countAbove') for length in WINDOWS}
              for universe in ('candidate', 'broad')}
    broad, candidate = counts['broad'], counts['candidate']
    for code, closed in prices.items():
        if code == '2330':
            continue
        last20, last60 = deque(), deque()
        sum20 = sum60 = 0.0
        for i, close in enumerate(closed):
            if not close:
                continue
            last20.append(close)
            last60.append(close)
            sum20 += close
            sum60 += close
            if len(last20) > 20:
                sum20 -= last20.popleft()
            if len(last60) > 60:
                sum60 -= last60.popleft()
            if not cutoffs[i] or len(last20) < 20:
                continue
            is_broad = i >= 60 and bool(closed[i - 60])
            is_candidate = code in rosters[i]
            # Remove a few floating-point ulps so constant prices are ties.
            above20 = close > sum20 / 20 + close * 1e-12
            ready60 = len(last60) == 60
            above60 = ready60 and close > sum60 / 60 + close * 1e-12
            if is_broad:
                broad['valid20'][i] += 1
                broad['countAbove20'][i] += above20
                if ready60:
                    broad['valid60'][i] += 1
                    broad['countAbove60'][i] += above60
            if is_candidate:
                candidate['valid20'][i] += 1
                candidate['countAbove20'][i] += above20
                if ready60:
                    candidate['valid60'][i] += 1
                    candidate['countAbove60'][i] += above60
    for group in counts.values():
        for length in WINDOWS:
            group[f'above{length}'] = [num / den if den else None
                                        for num, den in zip(group[f'countAbove{length}'], group[f'valid{length}'])]
    candidate['rosterCutoff'], candidate['rosterSize'] = cutoffs, sizes
    return counts
