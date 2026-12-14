"""Close-based daily regimes, effective on the following session."""
from collections import deque
from dataclasses import dataclass
from statistics import fmean


FIRST = '2019-05-06'


@dataclass(frozen=True)
class Rule:
    label: str
    trigger: str
    recover: str
    shelter: str


RULES = {
    'market_cash': Rule(
        '0050 年線轉現金',
        '0050 含息收盤連兩日低於 200 日均線',
        '0050 含息收盤連兩日高於 200 日均線',
        '現金',
    ),
    'breadth_rotate': Rule(
        '大盤廣度輪動',
        '全市場符合行情條件的個股，連兩日低於 40% 站上各自 20 日均線',
        '同一比例連兩日高於 55%',
        '0050 年線防守',
    ),
    'relative_cash': Rule(
        '相對轉弱後持現金',
        '原版影子淨值除以 0050 含息收盤的比值，連兩日低於自身 20 日均線',
        '同一比值連三日高於自身 20 日均線',
        '現金',
    ),
    'relative_rotate': Rule(
        '相對強弱輪動',
        '原版影子淨值除以 0050 含息收盤的比值，連兩日低於自身 20 日均線',
        '同一比值連三日高於自身 20 日均線',
        '0050 年線防守',
    ),
    'relative60_rotate': Rule(
        '相對強弱輪動（60 日）',
        '原版影子淨值除以 0050 含息收盤的比值，連兩日低於自身 60 日均線',
        '同一比值連三日高於自身 60 日均線',
        '0050 年線防守',
    ),
    'giveback_rotate': Rule(
        '相對回吐輪動',
        '原版相對 0050 淨值比跌到近 20 日高點的 95% 或以下',
        '同一比值連三日高於自身 20 日均線與五個交易日前，且仍在近 20 日高點的 95% 以上',
        '0050 年線防守',
    ),
    'quality_rotate': Rule(
        '交易勝率輪動',
        '原版影子組合最近 10 筆平倉至多 3 筆獲利，且 10 筆淨報酬算術平均為負',
        '影子組合最近 10 筆平倉至少 5 筆獲利，或 10 筆淨報酬算術平均為正',
        '0050 年線防守',
    ),
    'combined_rotate': Rule(
        '廣度與相對回吐輪動',
        '大盤廣度輪動或相對回吐輪動任一規則觸發防守',
        '兩條規則同時回到強勢股模式',
        '0050 年線防守',
    ),
}


@dataclass
class Regime:
    leave_after: int
    return_after: int
    attack: bool = True
    below: int = 0
    above: int = 0

    def step(self, leave, recover):
        self.below = self.below + 1 if leave else 0
        self.above = self.above + 1 if recover else 0
        if self.attack and self.below >= self.leave_after:
            self.attack = False
            self.above = 0
        elif not self.attack and self.above >= self.return_after:
            self.attack = True
            self.below = 0
        return self.attack


def compile_states(days, closes, fractions, shadow, sold, *, relative_window=20, breadth_edges=(.40,.55)):
    assert len(days) == len(fractions)
    markets = Regime(2, 2)
    width_state = Regime(2, 2)
    relative_state = Regime(2, 3)
    relative60_state = Regime(2, 3)
    giveback_state = Regime(1, 3)
    quality_state = Regime(1, 1)
    close_window = deque(maxlen=200)
    ratio_window = deque(maxlen=relative_window)
    ratio60_window = deque(maxlen=60)
    closed_trades = deque(maxlen=10)
    relative = relative60 = giveback = market_up = True
    states = {key: {} for key in RULES}
    metrics = {}
    first = days.index(FIRST)
    for index, day in enumerate(days):
        close = closes.get(day)
        market_ma = None
        if close is not None:
            close_window.append(close)
            market_ma = fmean(close_window) if len(close_window) == close_window.maxlen else None
            market_up = markets.step(market_ma is not None and close < market_ma,
                                     market_ma is not None and close > market_ma)
        broad = fractions[index]
        width_up = width_state.step(broad is not None and broad < breadth_edges[0],
                                    broad is not None and broad > breadth_edges[1])
        if index < first:
            continue
        nav = shadow.get(day)
        if nav is None:
            break
        baseline_ratio = ratio_ma = ratio60_ma = drawdown = None
        if close is not None:
            baseline_ratio = nav / close
            ratio_window.append(baseline_ratio)
            ratio60_window.append(baseline_ratio)
            ratio_ma = fmean(ratio_window) if len(ratio_window) == ratio_window.maxlen else None
            ratio60_ma = fmean(ratio60_window) if len(ratio60_window) == ratio60_window.maxlen else None
            drawdown = baseline_ratio / max(ratio_window) - 1
            rel_down = ratio_ma is not None and baseline_ratio < ratio_ma
            rel_up = ratio_ma is not None and baseline_ratio > ratio_ma
            relative = relative_state.step(rel_down, rel_up)
            relative60 = relative60_state.step(ratio60_ma is not None and baseline_ratio < ratio60_ma,
                                              ratio60_ma is not None and baseline_ratio > ratio60_ma)
            giveback = giveback_state.step(ratio_ma is not None and drawdown <= -.05,
                                            rel_up and drawdown > -.05 and baseline_ratio > ratio_window[-6])
        closed_trades.extend(sold.get(day, ()))
        wins = sum(r > 0 for r in closed_trades)
        mean = fmean(closed_trades) if len(closed_trades) == closed_trades.maxlen else None
        quality = quality_state.step(mean is not None and wins <= 3 and mean < 0,
                                     mean is not None and (wins >= 5 or mean > 0))
        defense = 'etf' if market_up else 'cash'
        marks = {
            'market_cash': 'attack' if market_up else 'cash',
            'breadth_rotate': 'attack' if width_up else defense,
            'relative_cash': 'attack' if relative else 'cash',
            'relative_rotate': 'attack' if relative else defense,
            'relative60_rotate': 'attack' if relative60 else defense,
            'giveback_rotate': 'attack' if giveback else defense,
            'quality_rotate': 'attack' if quality else defense,
            'combined_rotate': 'attack' if width_up and giveback else defense,
        }
        for key, mark in marks.items():
            states[key][index + 1] = mark
        metrics[day] = {'price': close, 'marketMA': market_ma, 'broad': broad,
                        'relative': baseline_ratio, 'relativeMA': ratio_ma, 'relativeMA60': ratio60_ma,
                        'relativeDrawdown': drawdown,
                        'recentWins': wins if mean is not None else None, 'recentMean': mean}
    return states, metrics


def close_to_open(days, tape):
    return [(days[index-1], days[index], state) for index, state in tape.items()
            if index < len(days) and tape.get(index-1, 'attack') != state]
