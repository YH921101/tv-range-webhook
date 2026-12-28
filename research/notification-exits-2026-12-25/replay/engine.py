"""Explicit daily-bar execution model. No network, database, or live orders."""
from dataclasses import dataclass
from datetime import date
import math

@dataclass(frozen=True)
class Exit:
    reason:str
    trigger_index:int
    exit_index:int
    pricing:str
    raw_exit:float
    target:float

def find_exit(side,target,stop,bars,mode='daily_alert_next_open',horizon=20,stop_bars=3):
    if side not in ('買い','空売り'):raise ValueError('Unknown side')
    if mode not in ('daily_alert_next_open','preplaced_target_limit','fixed_hold'):raise ValueError('Unknown mode')
    if not bars:return None
    long=side=='買い';streak=0
    for i,b in enumerate(bars[:horizon]):
        if mode=='preplaced_target_limit':
            beyond=b['open']>=target if long else b['open']<=target
            cross=b['high']>target if long else b['low']<target
            if beyond:
                return Exit('target_open_gap',i,i,'protected_limit_open',b['open'],target)
            if cross:
                return Exit('target_limit',i,i,'limit',target,target)
        if mode=='fixed_hold':continue
        broken=b['close']<stop if long else b['close']>stop
        streak=streak+1 if broken else 0
        touch=b['high']>=target if long else b['low']<=target
        reason='stop_3_closes' if streak>=stop_bars else 'target_daily_touch' if touch and mode=='daily_alert_next_open' else None
        if reason:
            if i+1>=len(bars):return None
            return Exit(reason,i,i+1,'market_open',bars[i+1]['open'],target)
    if len(bars)>horizon:
        return Exit('time_20_sessions',horizon-1,horizon,'market_open',bars[horizon]['open'],target)
    return None

def cash_dividends(dividends,entry_date,exit_date):
    return sum(d['amount'] for d in dividends if entry_date<d['date']<=exit_date)

def account(side,bars,exit,cost,dividends=()):
    sign=1 if side=='買い' else -1
    slip=cost['market_slippage_bps_each_leg']/10000
    commission=cost['commission_bps_each_leg']/10000
    entry=bars[0]['open']*(1+sign*slip)
    if exit.pricing=='limit':fill=exit.target
    elif exit.pricing=='protected_limit_open':
        raw=exit.raw_exit*(1-sign*slip)
        fill=max(exit.target,raw) if sign==1 else min(exit.target,raw)
    else:fill=exit.raw_exit*(1-sign*slip)
    assert entry>0 and fill>0
    entry_date=bars[0]['date'];exit_date=bars[exit.exit_index]['date']
    gross_price=sign*(fill-entry)/entry*100
    no_slip_price=sign*(exit.raw_exit-bars[0]['open'])/bars[0]['open']*100
    dividend_per_share=cash_dividends(dividends,entry_date,exit_date)
    dividend_pct=sign*dividend_per_share/entry*100
    commission_pct=commission*(entry+fill)/entry*100
    marked_days=0.0
    for i in range(exit.exit_index):
        days=(date.fromisoformat(bars[i+1]['date'])-date.fromisoformat(bars[i]['date'])).days
        if days<=0:raise ValueError('Non-ascending dates')
        marked_days+=bars[i]['close']*days
    if marked_days==0:marked_days=entry
    borrow_factor=marked_days/entry/365*100 if sign==-1 else 0.0
    borrow_pct=borrow_factor*cost['short_borrow_annual_pct']/100
    calendar_days=max(1,(date.fromisoformat(exit_date)-date.fromisoformat(entry_date)).days)
    financing_pct=(calendar_days/365*cost.get('long_financing_annual_pct',0)) if sign==1 else 0.0
    net=gross_price+dividend_pct-commission_pct-borrow_pct-financing_pct
    values=dict(entry_raw=bars[0]['open'],entry_fill=entry,exit_raw=exit.raw_exit,exit_fill=fill,
                entry_date=entry_date,exit_date=exit_date,exit_reason=exit.reason,
                held_calendar_days=calendar_days,exit_session=exit.exit_index+1,
                gross_price_pct=gross_price,no_slip_price_pct=no_slip_price,
                slippage_impact_pct=no_slip_price-gross_price,dividend_per_share=dividend_per_share,
                dividend_pct=dividend_pct,commission_pct=commission_pct,borrow_pct=borrow_pct,
                borrow_pct_per_annual_fraction=borrow_factor,financing_pct=financing_pct,
                net_pct=net,net_no_borrow_pct=net+borrow_pct)
    assert all(math.isfinite(v) for v in values.values() if isinstance(v,(int,float)))
    return values

def borrowed_fee_at_rate(result,annual_pct):
    return result['borrow_pct_per_annual_fraction']*annual_pct/100
