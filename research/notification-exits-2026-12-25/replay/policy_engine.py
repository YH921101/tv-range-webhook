"""Daily decision and partial-exit simulator; all choices use information available by close."""
from dataclasses import dataclass
from engine import Exit,account,find_exit

@dataclass(frozen=True)
class Leg:
    weight:float
    exit:Exit
    realized:bool=True

def simulate_legs(record,policy,base_cost):
    bars=record['bars']
    if not bars:return []
    long=record['side']=='買い';sign=1 if long else -1
    h=policy['horizon'];target=record['midpoint'] if policy['target']=='mid' else record['target']
    if policy.get('execution')=='limit':
        e=find_exit(record['side'],target,record['stop'],bars,'preplaced_target_limit',h,policy['stop_bars'])
        if e:return [Leg(1,e)]
        last=len(bars)-1
        return [Leg(1,Exit('open_mark',last,last,'market_close',bars[last]['close'],target),False)]
    slip=base_cost['market_slippage_bps_each_leg']/10000
    anchor=bars[0]['open']*(1+sign*slip)
    best=anchor;streak=0;remaining=1.;legs=[];partial_done=False
    for i,b in enumerate(bars[:h]):
        # Partial fills from a prior day's decision have occurred at this day's open.
        broken=b['close']<record['stop'] if long else b['close']>record['stop']
        streak=streak+1 if broken else 0
        best=max(best,b['close']) if long else min(best,b['close'])
        price_change=sign*(b['close']/anchor-1)*100
        trail_change=sign*(b['close']/best-1)*100
        reason=None
        if streak>=policy['stop_bars']:reason='edge_stop'
        elif policy.get('loss_pct') and price_change<=-policy['loss_pct']:reason='loss_close_guard'
        elif policy.get('break_even') and partial_done and price_change<0:reason='remaining_entry_price_stop'
        elif policy.get('trail_pct') and trail_change<=-policy['trail_pct']:reason='favorable_close_trailing_stop'
        hit_target=(b['high']>=target if long else b['low']<=target) if policy['target']!='none' else False
        hit_mid=b['high']>=record['midpoint'] if long else b['low']<=record['midpoint']
        if reason is None and hit_target:reason='target_'+policy['target']
        if reason is None and i==h-1:reason='time_expiry'
        if reason:
            if i+1<len(bars):
                legs.append(Leg(remaining,Exit(reason,i,i+1,'market_open',bars[i+1]['open'],target)))
                remaining=0.
            break
        if policy.get('partial') and not partial_done and hit_mid:
            if i+1<len(bars):
                legs.append(Leg(.5,Exit('center_half',i,i+1,'market_open',bars[i+1]['open'],record['midpoint'])))
                remaining=.5;partial_done=True
            else:break
    if remaining:
        last=min(len(bars)-1,h-1)
        legs.append(Leg(remaining,Exit('open_mark',last,last,'market_close',bars[last]['close'],target),False))
    assert abs(sum(x.weight for x in legs)-1)<1e-12
    assert all(x.weight>0 for x in legs)
    assert all(x.exit.exit_index<len(bars) for x in legs)
    return legs

def aggregate_trade(record,legs,cost):
    if not legs:return dict(status='not_entered',net_pct=None)
    accounts=[(leg,account(record['side'],record['bars'],leg.exit,cost,record['dividends'])) for leg in legs]
    fields=('net_pct','gross_price_pct','dividend_pct','commission_pct','borrow_pct','slippage_impact_pct')
    result={field:sum(leg.weight*a[field] for leg,a in accounts) for field in fields}
    realized=sum(leg.weight for leg,_ in accounts if leg.realized)
    last=max(leg.exit.exit_index for leg,_ in accounts)
    result.update(status='closed' if realized==1 else 'open',realized_fraction=realized,
                  entry_date=record['bars'][0]['date'],end_date=record['bars'][last]['date'],
                  end_pricing=next(leg.exit.pricing for leg,_ in reversed(accounts) if leg.exit.exit_index==last),
                  legs=len(legs),reasons=';'.join(leg.exit.reason for leg,_ in accounts),
                  held_sessions_weighted=sum(leg.weight*(leg.exit.exit_index+(1 if leg.exit.pricing=='limit' else 0)) for leg,_ in accounts))
    return result
