"""Historical order limits and replay; no broker connections."""
from array import array
from collections import Counter, deque
import csv
from dataclasses import dataclass
from math import floor, isclose, isfinite


FEE = 0.001425


SLIPPAGE = 0.0005


STOCK_TAX = 0.003


BUY_FACTOR = (1 + SLIPPAGE) * (1 + FEE)


SELL_FACTOR = (1 - SLIPPAGE) * (1 - FEE - STOCK_TAX)


def read_prices(path):
    fields = ('open', 'high', 'low', 'close', 'adjclose', 'volume')
    with path.open(encoding='utf-8-sig', newline='') as stream:
        raw = [(row['date'], *(float(row[key]) for key in fields)) for row in csv.DictReader(stream)]
    dates = [row[0] for row in raw]
    assert dates and dates == sorted(set(dates)), path
    assert all(all(isfinite(x) and x > 0 for x in row[1:6]) and isfinite(row[-1]) and row[-1] >= 0
               for row in raw), path
    return raw


BUY_LOCK = 8


BUY_OPEN_BOUND = 32


ENTRY_MASK = 3


EPSILON = 1e-12


ETF_TAX = 0.001


EXIT = 4


SELL_LOCK = 16


SELL_OPEN_BOUND = 64


@dataclass(frozen=True)
class Feed:
    opening: array
    close: array
    flags: bytearray
    refill_flags: bytearray | None = None


@dataclass
class Holding:
    initial: float
    quantity: float
    buy_index: int
    mark: float
    mark_index: int
    inherited_exit: bytearray | None = None
    slot: int | None = None
    first_trading_index: int | None = None
    quote_code: str | None = None


@dataclass
class History:
    days: list
    equity: list
    capital_exposure: list
    counts: list
    fills: list
    events: Counter
    open_positions: dict
    cash: float
    etf_exposure: list | None = None


def order_cost(quantity, opening, side, tax):
    notional = quantity * opening
    impact = notional * SLIPPAGE
    exchange_amount = notional + impact if side == 'buy' else notional - impact
    brokerage = exchange_amount * FEE
    tax_amount = exchange_amount * tax if side == 'sell' else 0
    return notional, impact + brokerage + tax_amount


WINDOW = 20


PARTICIPATION = .05


STARTING_CASH = 1_000_000


class Liquidity:
    def __init__(self, context):
        self.context = context
        self.pages = {}

    def _ticker(self, code):
        c = self.context
        capacities = array('d',[0])*len(c.calendar)
        observed = array('d',[0])*len(c.calendar)
        history = deque()
        total = 0
        for day, _, _, _, raw, adjusted, vol in read_prices(c.source/(code+'.csv')):
            index = c.indices[day]
            if vol <= 0:
                continue
            if len(history)==WINDOW:
                capacities[index] = PARTICIPATION*(total/WINDOW)
            adjusted_quantity = vol*(raw/adjusted)
            observed[index] = adjusted_quantity
            history.append(adjusted_quantity)
            total += adjusted_quantity
            if len(history)>WINDOW:
                total -= history.popleft()
        self.pages[code] = capacities, observed
        return self.pages[code]

    def get(self, code, index):
        limit, observed = self.pages.get(code) or self._ticker(code)
        return limit[index], observed[index]


def simulate(c, states, *, stress, liquidity, capital=STARTING_CASH, end=None, opening_model=None):
    holdings, pending, forced, receivables = {},{},{},{}
    buys, ranks, codes = (),{},()
    equity, exposures, counts, fills, events, state_log = [],[],[],[],Counter(),[]
    etf_exposures = []
    etf = None
    cash = 1.
    entry_intents = {}
    last_state = 'attack'
    end = c.end if end is None else end
    stock_actions = {row['effectiveDate']:row for row in c.successors}
    cash_actions = {row['effectiveDate']:row for row in c.actions}
    etf_factor = (1-SLIPPAGE)*(1-FEE-ETF_TAX)

    def order(side, code, q, opened, signal, reason=None, *, started=None, partial=None):
        tax = ETF_TAX if code=='0050' else STOCK_TAX
        local_feed = c.etf if code=='0050' else c.feed[code]
        notional, cost = order_cost(q,opened,side,tax)
        factor = etf_factor if code=='0050' else SELL_FACTOR
        row = {'date':day,'code':code,'side':side,'signalDate':c.calendar[signal],
               'rank':None if code=='0050' else ranks.get(code),'price':opened,'notional':notional,
               'amount':notional+cost if side=='buy' else notional*factor,'cost':cost,
               'possibleOnePriceLimit':bool(local_feed.flags[index] & (BUY_LOCK if side=='buy' else SELL_LOCK))}
        if side=='sell':
            assert started > 0 and isclose(row['amount'],notional-cost,rel_tol=1e-11)
            row.update(netReturn=row['amount']/started-1,realizedPnl=row['amount']-started)
        else:
            row['priorNav'] = nav
        if reason:
            row['reason']=reason
        if states is not None:
            row['regime']=state
        if partial is not None:
            row['partial'] = partial
        fills.append(row)
        return row

    def cap_for_order(code, q, side):
        requested=q
        if checking:
            limit, observed = opening_model.capacity(code,index,side)
        elif liquidity is not None:
            limit, observed = liquidity.get(code,index)
        else:
            return q, None, None
        available=max(0,limit-used_today[code])
        share_roundoff=EPSILON*capital if checking and available>0 else 0
        if q*capital > available+share_roundoff:
            events[f'{side}AdvClipped'] += 1
            q = available/capital
        if checking and opening_model.regular_lots:
            q = opening_model.regular_quantity(code,index,q*capital)/capital
        if checking and side=='sell' and available>0 and 0<q<requested and requested-q<=EPSILON:
            q=requested
        used_today[code]+=q*capital
        if q > EPSILON and used_today[code] > observed+1e-8:
            events[f'{side}AboveObservedDay'] += 1
        return q,limit,observed

    for index in range(c.first-1,end+1):
        day = c.calendar[index]
        blocked = set()
        used_today=Counter()
        if index>=c.first:
            checking = opening_model is not None and opening_model.applies(index)
            spendable = cash if checking and opening_model.prefunded else 1e20
            strict_slots = checking and getattr(opening_model,'preauction_slots',False)
            preauction_positions = len(holdings)+(etf is not None)
            preauction_owns_etf = etf is not None
            nav = equity[-1] if equity else 1.
            state = states.get(index,'attack') if states is not None else 'attack'
            cap = 3 if state=='attack' else 0
            if state != last_state:
                events['targetChanges'] += cap != (3 if last_state=='attack' else 0)
                last_state=state
            if state=='attack' and forced:
                events['regimeCancelledForcedOrders'] += len(forced)
                forced.clear()
            if cap==0:
                events['defensiveSessions'] += 1

            if etf is not None and state!='etf':
                opening=c.etf.opening[index]
                reason='regime_etf_exit'
                requested=etf.quantity
                if opening and not (stress and c.etf.flags[index] & SELL_OPEN_BOUND):
                    q, _, _ = cap_for_order('0050',requested,'sell') if checking else (requested,None,None)
                    unfilled=q<=EPSILON
                    if not unfilled:
                        partial=q<etf.quantity-1e-12
                        basis=etf.initial*q/etf.quantity if partial else etf.initial
                        fill=order('sell','0050',q,opening,index-1,reason,started=basis,partial=partial if checking else None)
                        cash+=fill['amount']
                        if partial:
                            etf.initial-=basis
                            etf.quantity-=q
                            events['partialEtfSells'] += 1
                        else:
                            etf=None
                        events['regimeEtfSells'] += 1
                    if checking:
                        opening_model.audit(index,'0050','sell',requested*capital,0 if unfilled else q*capital,
                                            opening,index-1,reason,'quantity_zero' if unfilled else 'fill',None)
                else:
                    events['regimeEtfExitBlocked'] += 1
                    if checking:
                        opening_model.audit(index,'0050','sell',requested*capital,0,opening,index-1,reason,
                                            'price_limit' if opening else 'no_open',None)

            if (action := stock_actions.get(day)) and action['code'] in holdings:
                old,new=action['code'],action['successor']
                key=f'{new}@{old}' if new in holdings else new
                position=holdings.pop(old)
                assert c.calendar[position.mark_index]==action['lastTradingDay'] and c.feed[new].close[index]
                position.quantity*=action['adjustedQuantityRatio']
                position.mark/=action['adjustedQuantityRatio']
                position.inherited_exit=action['exitMask']
                position.first_trading_index=action.get('firstTradableIndex')
                position.quote_code=new if key!=new else None
                holdings[key]=position
                for orders in (pending,forced):
                    if old in orders:
                        orders[key]=orders.pop(old)
                events['stockConversions'] += 1

            if not cap:
                for key in sorted(holdings):
                    if key not in pending and key not in forced:
                        forced[key]=index-1
                        events['forcedOrders'] += 1

            for key, signal in sorted((pending | forced).items()):
                lot=holdings[key]
                code=lot.quote_code or key
                security=c.feed[code]
                opening=security.opening[index]
                reason='regime_defense' if key in forced else 'structure_exit'
                requested=lot.quantity
                if lot.first_trading_index is not None and index<lot.first_trading_index:
                    events['sellPendingSuccessor'] += 1
                    if checking:
                        opening_model.audit(index,code,'sell',requested*capital,0,opening,signal,reason,
                                            'successor_pending',ranks.get(code))
                    continue
                if not opening:
                    events['sellNoOpen'] += 1
                    if checking:
                        opening_model.audit(index,code,'sell',requested*capital,0,opening,signal,reason,
                                            'no_open',ranks.get(code))
                    continue
                if stress and security.flags[index] & SELL_OPEN_BOUND:
                    events['sellLimitBlocked'] += 1
                    if checking:
                        opening_model.audit(index,code,'sell',requested*capital,0,opening,signal,reason,
                                            'price_limit',ranks.get(code))
                    continue
                q, limit, actual=cap_for_order(code,lot.quantity,'sell')
                if checking:
                    opening_model.audit(index,code,'sell',requested*capital,(q if q>EPSILON else 0)*capital,opening,signal,reason,
                                        'fill' if q>EPSILON else 'quantity_zero',ranks.get(code))
                if q<=EPSILON:
                    events['sellNoAdv'] += 1
                    continue
                partial=q<lot.quantity
                basis=lot.initial*q/lot.quantity if partial else lot.initial
                reason='regime_defense' if key in forced else None
                fill=order('sell',code,q,opening,signal,reason,started=basis,
                           partial=partial if liquidity is not None else None)
                cash+=fill['amount']
                if lot.quote_code:
                    fill['holdingKey']=key
                if liquidity is not None:
                    fill.update(adjustedShares=q*capital,advLimit=limit,dayShares=actual)
                if partial:
                    lot.quantity-=q
                    lot.initial-=basis
                    events['partialSells'] += 1
                else:
                    del holdings[key]
                    pending.pop(key,None)
                    forced.pop(key,None)
                    blocked.add(code)
                if reason:
                    events['forcedSells'] += 1

            if checking:
                for code in list(entry_intents):
                    security=c.feed[code]
                    still_valid=(cap and code in ranks and code not in pending and code not in forced and
                                 code not in blocked and security.close[index-1] and security.flags[index-1]&ENTRY_MASK)
                    if not still_valid:
                        original, remaining, budget=entry_intents.pop(code)
                        opening_model.audit(index,code,'buy',None if remaining is None else remaining*capital,0,0,
                                            original,'equity_buy','cancel_signal',ranks.get(code))
                live_spots=cap-len(holdings)-(etf is not None)
                if strict_slots:
                    live_spots=min(live_spots,cap-preauction_positions)
                vacant=live_spots-sum(code not in holdings for code in entry_intents)
                if vacant>0:
                    selected=[(code,signal) for code,signal in buys if code not in entry_intents][:vacant]
                    for code,signal in selected:
                        entry_intents[code]=(signal,None,nav/3)
                for code,(initial_signal,remaining,budget) in list(entry_intents.items()):
                    security=c.feed[code]
                    opening=security.opening[index]
                    limit_blocked=stress and bool(security.flags[index]&BUY_OPEN_BOUND)
                    if not opening or limit_blocked:
                        opening_model.audit(index,code,'buy',None if remaining is None else remaining*capital,0,
                                            opening,initial_signal,'equity_buy',
                                            'price_limit' if limit_blocked else 'no_open',ranks.get(code))
                        continue
                    if remaining is None:
                        order_reference=security.close[index-1] if strict_slots else opening
                        remaining=budget/(BUY_FACTOR*order_reference)
                        entry_intents[code]=(initial_signal,remaining,budget)
                    spend=min(cash,spendable,budget,nav/3)
                    wanted=min(remaining,spend/(BUY_FACTOR*opening))
                    if wanted<=EPSILON:
                        opening_model.audit(index,code,'buy',remaining*capital,0,opening,initial_signal,'equity_buy',
                                            'prefunding' if spendable<=EPSILON else 'no_cash',ranks.get(code))
                        continue
                    q,limit,actual=cap_for_order(code,wanted,'buy')
                    if q<=EPSILON:
                        status='odd_residual' if opening_model.regular_lots and wanted*capital*opening_model.scale(code,index)<1000 else 'quantity_zero'
                        opening_model.audit(index,code,'buy',remaining*capital,0,opening,initial_signal,'equity_buy',
                                            status,ranks.get(code))
                        if status=='odd_residual':
                            entry_intents.pop(code)
                        continue
                    fill=order('buy',code,q,opening,index-1)
                    amount=min(spend,fill['amount'])
                    fill.update(amount=amount,adjustedShares=q*capital,advLimit=limit,dayShares=actual,
                                originalSignalDate=c.calendar[initial_signal])
                    cash-=amount
                    spendable-=amount
                    opening_model.audit(index,code,'buy',remaining*capital,q*capital,opening,initial_signal,
                                        'equity_buy','fill',ranks.get(code))
                    if code in holdings:
                        holdings[code].quantity+=q
                        holdings[code].initial+=amount
                    else:
                        holdings[code]=Holding(amount,q,index,security.close[index],index)
                    if remaining-q>EPSILON and budget-amount>EPSILON:
                        entry_intents[code]=(initial_signal,remaining-q,budget-amount)
                        events['partialStockBuys']+=1
                    else:
                        entry_intents.pop(code)
            elif entry_intents:
                entry_intents.clear()

            for code, signal in (() if checking else buys):
                if len(holdings)+(etf is not None)>=cap:
                    events['buyCapacityBlocked'] += 1
                    continue
                security=c.feed[code]
                opening=security.opening[index]
                if not opening:
                    events['buyNoOpen'] += 1
                    continue
                if stress and security.flags[index] & BUY_OPEN_BOUND:
                    events['buyLimitBlocked'] += 1
                    continue
                budget=min(cash,nav/3)
                if budget<=EPSILON:
                    events['buyCashBlocked'] += 1
                    continue
                wanted=budget/(BUY_FACTOR*opening)
                q,limit,actual=cap_for_order(code,wanted,'buy')
                if q<=EPSILON:
                    events['buyNoAdv'] += 1
                    continue
                fill=order('buy',code,q,opening,signal)
                amount=budget if q==wanted else min(budget,fill['amount'])
                fill['amount']=amount
                cash-=amount
                assert code not in holdings and code not in blocked
                holdings[code]=Holding(amount,q,index,security.close[index],index)
                if liquidity is not None:
                    fill.update(adjustedShares=q*capital,advLimit=limit,dayShares=actual)

            if state=='etf' and cash>EPSILON and len(holdings)<3:
                opening=c.etf.opening[index]
                reason='regime_etf_entry'
                amount_budget=min(cash,spendable)
                if strict_slots and not preauction_owns_etf and preauction_positions>=3:
                    opening_model.audit(index,'0050','buy',None,0,opening,index-1,reason,'slot_prefunding',None)
                elif opening and not (stress and c.etf.flags[index] & BUY_OPEN_BOUND):
                    funded_max=amount_budget/(BUY_FACTOR*opening)
                    wanted=funded_max
                    if strict_slots and c.etf.close[index-1]:
                        wanted=min(wanted,amount_budget/(BUY_FACTOR*c.etf.close[index-1]))
                    quantity, _, _ = cap_for_order('0050',wanted,'buy') if checking else (wanted,None,None)
                    if quantity>EPSILON:
                        fill=order('buy','0050',quantity,opening,index-1,reason)
                        amount=amount_budget if quantity==funded_max else min(amount_budget,fill['amount'])
                        fill['amount']=amount
                        if etf is None:
                            etf=Holding(amount,quantity,index,c.etf.close[index],index)
                        else:
                            etf.initial+=amount
                            etf.quantity+=quantity
                        cash-=amount
                        events['regimeEtfBuys'] += 1
                    if checking:
                        status='fill' if quantity>EPSILON else 'prefunding' if wanted<=EPSILON else 'quantity_zero'
                        opening_model.audit(index,'0050','buy',wanted*capital,quantity*capital,opening,index-1,
                                            reason,status,None)
                else:
                    events['regimeEtfBuyBlocked'] += 1
                    if checking:
                        status='price_limit' if opening else 'no_open'
                        opening_model.audit(index,'0050','buy',None,0,opening,index-1,reason,status,None)

            for key,lot in holdings.items():
                security=c.feed[lot.quote_code or key]
                if security.close[index]:
                    lot.mark=security.close[index]
                    lot.mark_index=index
                    flags=security.flags if lot.inherited_exit is None else lot.inherited_exit
                    if flags[index] & EXIT:
                        pending.setdefault(key,index)
            if (action := cash_actions.get(day)) and action['code'] in holdings:
                code=action['code']
                lot=holdings.pop(code)
                pending.pop(code,None)
                forced.pop(code,None)
                blocked.add(code)
                assert c.calendar[lot.mark_index]==action['lastTradingDay']
                value=action['cashPerAdjustedShare']*lot.quantity
                cost=value*action.get('taxableFraction',1)*STOCK_TAX+action.get('flatFee',0)/capital
                receivables[code]=(lot,action,value,cost,0.)
            for code,(lot,action,value,cost,paid) in list(receivables.items()):
                if day==action.get('advancePaymentDate'):
                    paid=lot.quantity*action['advancePerAdjustedShare']
                    cash+=paid
                    receivables[code]=(lot,action,value,cost,paid)
                if day==action['paymentDate']:
                    cash+=value-cost-paid
                    del receivables[code]
                    fills.append({'date':day,'code':code,'side':'sell','reason':action.get('reason','cash_share_conversion'),
                                  'signalDate':action['disclosedDate'],'rank':None,'price':action['cashPerAdjustedShare'],
                                  'notional':value,'amount':value-cost,'cost':cost,'netReturn':(value-cost)/lot.initial-1,
                                  'realizedPnl':value-cost-lot.initial})
                    events['cashConversions'] += 1
            stock_value=sum(lot.quantity*lot.mark*SELL_FACTOR for lot in holdings.values())
            receivable_value=sum(value-cost-paid for _,_,value,cost,paid in receivables.values())
            etf_value=0
            if etf is not None:
                if c.etf.close[index]:
                    etf.mark=c.etf.close[index]
                    etf.mark_index=index
                etf_value=etf.quantity*etf.mark*etf_factor
            account=cash+stock_value+receivable_value+etf_value
            assert cash>=0 and account>0
            number=len(holdings)+(etf is not None)
            assert number<=3
            equity.append(account)
            exposures.append((stock_value+etf_value)/account)
            etf_exposures.append(etf_value/account)
            counts.append(number)
            state_log.append(state)
            if len(holdings)>cap:
                assert set(holdings)<=(set(pending)|set(forced))
                events['aboveCapDays'] += 1

        if index in c.weekly:
            codes=c.weekly[index]
            ranks={code:rank for rank,code in enumerate(codes,1)}
        occupied={lot.quote_code or code for code,lot in holdings.items()}
        buys=tuple((code,index) for code in codes if code not in occupied and code not in blocked
                   and c.feed[code].close[index] and c.feed[code].flags[index] & ENTRY_MASK)

    open_positions={}
    for key,lot in holdings.items():
        value=lot.quantity*lot.mark*SELL_FACTOR
        open_positions[key]={'buyDate':c.calendar[lot.buy_index],'lastQuote':c.calendar[lot.mark_index],
                             'initial':lot.initial,'value':value,'unrealizedPnl':value-lot.initial,
                             'staleSessions':end-lot.mark_index}
        if lot.quote_code:
            open_positions[key]['code']=lot.quote_code
    for key,(lot,action,value,cost,paid) in receivables.items():
        open_positions[key]={'buyDate':c.calendar[lot.buy_index],'lastQuote':action['lastTradingDay'],
                             'initial':lot.initial,'value':value-cost-paid,'unrealizedPnl':value-cost-lot.initial,
                             'staleSessions':0,'receivable':True}
    if etf is not None:
        value=etf.quantity*etf.mark*etf_factor
        open_positions['0050']={'buyDate':c.calendar[etf.buy_index],'lastQuote':c.calendar[etf.mark_index],
                                'initial':etf.initial,'value':value,'unrealizedPnl':value-etf.initial,
                                'staleSessions':end-etf.mark_index}
    assert isclose(equity[-1],cash+sum(lot['value'] for lot in open_positions.values()),rel_tol=1e-10)
    assert isclose(equity[-1],1+sum(f.get('realizedPnl',0) for f in fills)+
                   sum(lot['unrealizedPnl'] for lot in open_positions.values()),rel_tol=1e-10)
    assert all(f['signalDate']<f['date'] for f in fills)
    if liquidity is not None:
        # Measure all orders together when two cost bases of a successor coexist.
        counted={}
        for f in fills:
            if 'advLimit' in f:
                assert f['adjustedShares']<=f['advLimit']+1e-6
                key=f['date'],f['code']
                counted[key]=counted.get(key,0)+f['adjustedShares']
                assert counted[key]<=f['advLimit']+1e-6
    return History(c.calendar[c.first:end+1],equity,exposures,counts,fills,events,open_positions,cash,etf_exposures),state_log


FROM, TO = '2021-01-04','2022-12-30'


class Opening:
    def __init__(self, context, historic, mode, prefunded, regular_lots, audit=True, auction=None, quote_cache=None,
                 preauction_slots=False):
        self.c = context
        self.historic = historic
        self.mode = mode
        self.prefunded = prefunded
        self.regular_lots = regular_lots
        self.preauction_slots = preauction_slots
        self.first = context.indices[FROM]
        self.last = context.indices[TO]
        self.ledger = [] if audit else None
        self.quotes = quote_cache if quote_cache is not None else {}
        self.auction = {} if auction is None else auction

    def applies(self, index):
        return self.first<=index<=self.last

    def quote(self, code, index):
        if code not in self.quotes:
            scale = array('d',[0])*len(self.c.calendar)
            opening = array('d',[0])*len(self.c.calendar)
            for day, op, _, _, raw, adjusted, volume in read_prices(self.c.source/(code+'.csv')):
                if volume>0:
                    i = self.c.indices[day]
                    scale[i] = adjusted/raw
                    opening[i] = op
            self.quotes[code]=(scale,opening)
        factors, prices=self.quotes[code]
        return factors[index], prices[index]

    def scale(self, code, index):
        return self.quote(code,index)[0]

    def limit_source(self, code, index):
        prior, total=self.historic.get(code,index)
        if self.mode=='priorAdv':
            return prior,total,None
        if self.mode=='dayVolumeUpperBound':
            return min(prior,total),total,None
        day=self.c.calendar[index]
        fact=self.auction.get((day,code))
        scale, op=self.quote(code,index)
        # Confirm date, auction identity and price before applying a supplied observation.
        if not fact or not scale or not isclose(op,fact['firstRegularOpen'],abs_tol=.001):
            return 0,total,None
        return min(prior,fact['rawOpeningShares']/scale),total,fact

    def capacity(self, code, index, side):
        limit, total, _ = self.limit_source(code,index)
        return limit,total

    def regular_quantity(self, code, index, adjusted_shares):
        if not self.regular_lots or not adjusted_shares:
            return adjusted_shares
        factor=self.scale(code,index)
        if not factor:
            return 0
        return floor((adjusted_shares*factor+1e-8)/1000)*1000/factor

    def audit(self, index, code, side, desired, filled, price, signal, reason, status, rank):
        if self.ledger is None:
            return
        day=self.c.calendar[index]
        scale, raw_open=self.quote(code,index)
        prior, total=self.historic.get(code,index)
        limit, _, fact=self.limit_source(code,index)
        if not scale:
            raw_request=raw_fill=None
        else:
            raw_request=None if desired is None else desired*scale
            raw_fill=filled*scale
        if status=='fill' and desired is not None and filled<desired-1e-6:
            status='partial'
        if status=='quantity_zero' and self.regular_lots and raw_request is not None and raw_request<1000-1e-5:
            status='odd_residual'
        self.ledger.append({
            'date':day,'code':code,'side':side,'signalDate':self.c.calendar[signal],'rank':rank,
            'reason':reason,'status':status,'openAdjusted':price or None,'openRaw':raw_open or None,
            'requestedShares':raw_request,'filledShares':raw_fill or 0.,'reportedDayShares':total*scale,
            'advCapShares':prior*scale,'eligibleCapShares':limit*scale,
            'observedAuctionShares':fact['rawOpeningShares'] if fact else None,
            'auctionSource':fact.get('source') if fact else None,
        })


UNPLACED = {'cancel_signal','no_open','price_limit','successor_pending','prefunding','slot_prefunding','no_cash'}


class FirstPrint(Opening):
    def __init__(self, context, volume, observations, participation, lots, *, audit, quotes, conflicts):
        super().__init__(context,volume,'firstPrint',True,lots,audit=audit,auction=observations,
                         quote_cache=quotes,preauction_slots=True)
        self.participation=participation
        self.conflicts=conflicts
        self.submitted=Counter()

    def evidence(self, code, index):
        pair=self.c.calendar[index],code
        if pair in self.conflicts:
            return 'conflicting_quotes',None
        fact=self.auction.get(pair)
        if fact is None:
            return 'missing_xq',None
        scale,opening=self.quote(code,index)
        if not scale or not isclose(opening,fact['firstTradePrice'],rel_tol=0,abs_tol=.001):
            return 'price_mismatch',None
        _,total=self.historic.get(code,index)
        if fact['firstTradeShares']>total*scale+.51:
            return 'volume_mismatch',None
        return 'matching_xq',fact

    def limit_source(self, code, index):
        prior,total=self.historic.get(code,index)
        reason,fact=self.evidence(code,index)
        if reason!='matching_xq':
            return min(prior,total),total,None
        limit=fact['firstTradeShares']*self.participation/self.scale(code,index)
        return min(prior,limit,total),total,fact

    def capacity(self, code, index, side):
        limit,total=super().capacity(code,index,side)
        if self.ledger is not None:
            self.submitted[(index,code,side)]+=1
        return limit,total

    def audit(self, index, code, side, desired, filled, price, signal, reason, status, rank):
        super().audit(index,code,side,desired,filled,price,signal,reason,status,rank)
        if self.ledger is None:
            return
        row=self.ledger[-1]
        proof,fact=self.evidence(code,index)
        key=(index,code,side)
        attempted=self.submitted[key]>0
        if attempted:
            self.submitted[key]-=1
        submitted=attempted and status not in UNPLACED
        row.update({'volumeTested':submitted,'volumeEvidence':proof,
                    'volumeModel':'xq_first_print_fraction' if fact else 'prior_adv_proxy',
                    'reportedFirstTradeShares':row.pop('observedAuctionShares'),
                    'firstTradeSource':row.pop('auctionSource'),
                    'matchedFirstTradePrice':None if fact is None else fact['firstTradePrice']})
        if submitted and fact:
            assert row['filledShares']<=fact['firstTradeShares']*self.participation+1e-5
