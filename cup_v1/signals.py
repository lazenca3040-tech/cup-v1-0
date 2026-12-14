"""Daily price structure, SuperTrend, and efficiency ratio."""
from dataclasses import dataclass
from statistics import fmean


TOLERANCE = 1 + 1e-10


def adjusted_bars(raw):
    for day, op, high, low, close, adjusted_close, _ in raw:
        factor = adjusted_close / close
        yield {
            'date': day,
            'open': op * factor,
            'high': high * factor,
            'low': low * factor,
            'close': adjusted_close,
            'raw_open': op,
        }


def supertrend(bars):
    first_ranges = []
    previous_close = None
    atr = None
    for bar in bars:
        high, low, close = bar['high'], bar['low'], bar['close']
        true_range = high - low
        if previous_close is not None:
            true_range = max(true_range, abs(high - previous_close), abs(low - previous_close))
        midpoint = (high + low) / 2
        if atr is None:
            first_ranges.append(true_range)
            if len(first_ranges) == 10:
                atr = fmean(first_ranges)
                upper, lower = midpoint + 3 * atr, midpoint - 3 * atr
                bullish = False
        else:
            atr = (9 * atr + true_range) / 10
            next_upper, next_lower = midpoint + 3 * atr, midpoint - 3 * atr
            if next_upper < upper or previous_close > upper:
                upper = next_upper
            if next_lower > lower or previous_close < lower:
                lower = next_lower
            bullish = close >= lower if bullish else close > upper
        if atr is not None:
            yield {**bar, 'bullish': bullish, 'lower_band': lower, 'upper_band': upper}
        previous_close = close


@dataclass(frozen=True)
class Pivot:
    index: int
    price: float


@dataclass(frozen=True)
class Breakout:
    index: int
    high: Pivot
    defended_low: Pivot


def confirmed_pivots(bars, today, radius=2):
    index = today - radius
    if index < radius:
        return None, None
    middle = bars[index]
    left = bars[index - radius:index]
    right = bars[index + 1:today + 1]
    upper = middle['high']
    lower = middle['low']
    high = upper >= max(bar['high'] for bar in left) and upper > max(bar['high'] for bar in right)
    low = lower <= min(bar['low'] for bar in left) and lower < min(bar['low'] for bar in right)
    return Pivot(index, upper) if high else None, Pivot(index, lower) if low else None


def buyback_setup(bars, radius=2):
    prior_high = recent_low = high_before_low = breakout = None
    broken_at = -1
    for i, bar in enumerate(bars):
        new_high, new_low = confirmed_pivots(bars, i, radius)
        if new_low:
            recent_low, high_before_low = new_low, prior_high
        if new_high:
            prior_high = new_high
        if breakout and bar['low'] * TOLERANCE < breakout.defended_low.price:
            breakout, broken_at = None, i
        if (
            recent_low and high_before_low and recent_low.index >= broken_at
            and bar['close'] > high_before_low.price * TOLERANCE
            and (not breakout or (
                high_before_low.index >= breakout.index
                and high_before_low.price > breakout.high.price * TOLERANCE
            ))
        ):
            breakout = Breakout(i, high_before_low, recent_low)

        route = None
        held_broken_high = False
        if breakout:
            if recent_low.index > breakout.index:
                if recent_low.price * TOLERANCE >= breakout.defended_low.price and bar['close'] > bars[i - 1]['high'] * TOLERANCE:
                    route = 'pullback'
                    pullback_start = max(breakout.index, high_before_low.index) + 1
                    held_broken_high = all(
                        point['low'] * TOLERANCE >= breakout.high.price for point in bars[pullback_start:i + 1]
                    )
            elif bar['close'] > breakout.high.price * TOLERANCE:
                route = 'breakout'
        reference = breakout.high if breakout else high_before_low
        yield bar['date'], {
            'route': route,
            'held_broken_high': held_broken_high,
            'resistance': bars[reference.index]['date'] if reference else None,
            'resistance_price': reference.price if reference else None,
            'defended_low': bars[breakout.defended_low.index]['date'] if breakout else None,
            'formed': bars[breakout.index]['date'] if breakout else None,
        }


def efficiency_values(bars, length=10):
    closes = [bar['close'] for bar in bars]
    daily_distance = [abs(after - before) for before, after in zip(closes, closes[1:])]
    readings = {}
    for i in range(length, len(bars)):
        distance = sum(daily_distance[i - length:i])
        readings[bars[i]['date']] = abs(closes[i] - closes[i - length]) / distance if distance else 0.0
    return readings


def build_frame(raw):
    bars = list(adjusted_bars(raw))
    settings = dict(buyback_setup(bars))
    trend = {bar['date']: bar for bar in supertrend(bars)}
    er10 = efficiency_values(bars)
    frame = []
    for price in bars:
        day = price['date']
        st = trend.get(day)
        bullish = st['bullish'] if st else False
        frame.append({
            **price, **settings[day],
            'bullish': bullish,
            'exit_line': st['upper_band'] if st and not bullish else 0.0,
            'er': {10: er10.get(day, 0.0)},
        })
    return frame
