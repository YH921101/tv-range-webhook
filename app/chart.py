"""チャート画像（Pillow）。旧 Render の描画を土台に、描くものをチャネル・反応点・ゾーンに変えた。

色は日本式（陽線＝赤、陰線＝青）。土台の四分類でチャネルの色を変える。
日本語フォントは CHART_FONT_PATH にファイルを置いたときだけ使う（無ければ英数字のみ）。
"""
from __future__ import annotations

import io
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import config, evidence, observations
from .indicators import Bar, Channel, Touches, sma, touches

CLASS_COLOR = {
    "uptrend_pause": (29, 95, 104),
    "bottoming": (43, 108, 168),
    "directionless": (138, 148, 158),
    "downtrend": (201, 122, 30),
}
CLASS_LABEL = {"uptrend_pause": "uptrend pause", "bottoming": "bottoming", "directionless": "directionless", "downtrend": "downtrend"}
UP_COLOR = (193, 64, 60)
DN_COLOR = (43, 108, 168)


def _font(size: int):
    from PIL import ImageFont
    if config.CHART_FONT_PATH:
        try:
            return ImageFont.truetype(config.CHART_FONT_PATH, size)
        except Exception:  # noqa: BLE001
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def render_png(row: Dict[str, Any], bars: Sequence[Bar], touch_info: Optional[Touches] = None) -> bytes:
    from PIL import Image, ImageDraw

    all_bars = list(bars)
    if len(all_bars) < 20:
        raise ValueError('not enough bars')
    if row.get('bar_date') and all_bars[-1].date != row['bar_date']:
        raise ValueError('last candle date does not match signal date')
    if row.get('ch_slope') is None:
        raise ValueError('channel slope is unknown')
    history = all_bars[-max(20, config.CHART_BARS):]
    length = int(row.get('ch_len') or 30)
    focus_count = max(20, config.CHART_FOCUS_BARS, length + 15)
    bars = history[-focus_count:]
    n = len(bars)
    upper, lower, mid = row.get('ch_upper'), row.get('ch_lower'), row.get('ch_mid')
    slope = row['ch_slope']
    off = (upper - lower) / 2.0 if upper and lower else 0.0
    extend = 10
    start = max(0, n - length)
    ch_color = (19, 91, 110)
    width, left, edge, top = 1600, 76, 1030, 190
    text_left = 1100
    f_small, f_title, f_price = _font(16), _font(21), _font(24)
    measure = ImageDraw.Draw(Image.new('RGB', (1, 1)))
    annotations = _price_annotations(row, all_bars)
    for entry in annotations:
        entry['label_lines'] = _wrap_text(measure, entry['label'], f_small, width - text_left - 18)
        entry['detail_lines'] = _wrap_text(measure, entry['detail'], f_small, width - text_left - 18)
        offset = 20 * len(entry['label_lines'])
        for link in entry.get('source_links', []):
            link['lines'] = _wrap_text(measure, link['text'], f_small, width-text_left-18)
            link['text_offset'] = offset
            offset += 20 * len(link['lines'])
        entry['height'] = max(offset, 20*(len(entry['label_lines'])+len(entry['detail_lines']))) + 8
    price_h = max(760, sum(e['height'] + 12 for e in annotations) + 32)
    bottom = top + price_h
    volume_top, volume_bottom = bottom + 62, bottom + 222
    height = volume_bottom + 76
    chart_w = edge - left
    min_p, max_p = _focus_bounds(row, bars, extend)
    price = row.get('price')
    zones = row.get('levels') or []

    def x_at(idx):
        return left + chart_w * idx / max(n - 1 + extend, 1)

    def y_at(value):
        return bottom - (value - min_p) / (max_p - min_p) * price_h

    img = Image.new('RGB', (width, height), 'white')
    draw = ImageDraw.Draw(img, 'RGBA')
    jp = bool(config.CHART_FONT_PATH)
    digits = 0 if (row.get('currency') or 'JPY') == 'JPY' else 2
    side = ('空売り候補' if row.get('c_side') == 'SHORT' else '買い候補') if jp else (row.get('c_side') or '')
    title = '%s %s | %s | %s' % (row.get('symbol') or '', _ascii(row.get('name') or ''), row.get('tf') or '1D', side)
    draw.text((left, 14), title, fill=(28, 39, 53, 255), font=f_title)
    draw.text((left, 44), '%s (%s%%)' % (_fmt(price, digits), _signed(row.get('change_pct'))), fill=(28, 39, 53, 255), font=f_price)
    draw.text((400, 50), '%s%s' % (row.get('bar_date') or '', ' PREVIEW' if row.get('mode') == 'preview' else ''), fill=(98, 110, 126, 255), font=f_small)
    metrics = '%dd channel | pos %s%% | width %s%% / %s ATR | slope %s ATR/d' % (
        length, _fmt(row.get('pos_pct'), 0), _fmt(row.get('width_pct'), 1), _fmt(row.get('width_atr'), 1), _fmt(row.get('slope_atr'), 2))
    draw.text((left, 80), metrics, fill=(98, 110, 126, 255), font=f_small)
    verified = {'match':'一致', 'mismatch':'不一致', 'skipped':'未検証'}.get(row.get('verify_status'), '未検証')
    quality = ('反応 上%s / 下%s  |  期間変更への頑健性 %s  |  照合 %s' if jp else 'Reactions U%s / L%s  |  Window robustness %s  |  Verify %s') % (
        row.get('touch_up') if row.get('touch_up') is not None else '-',
        row.get('touch_dn') if row.get('touch_dn') is not None else '-',
        _fmt(row.get('stability'), 2), verified if jp else (row.get('verify_status') or 'unchecked'))
    if row.get('_evidence_source') == 'yahoo_supplement':
        quality += '  |  根拠 Yahoo補完' if jp else '  |  Sources supplemented: Yahoo'
    draw.text((left, 106), quality, fill=(98, 110, 126, 255), font=f_small)
    draw.text((left, 132), _setup_status(row, jp), fill=(66, 78, 94, 255), font=f_small)
    for x, strength, label in ((left, '強', '根拠 強' if jp else 'Strong evidence'), (left + 185, '中', '中' if jp else 'Medium'), (left + 315, '弱', '弱' if jp else 'Weak')):
        style = _zone_style(strength)
        draw.line((x, 165, x + 28, 165), fill=style['color'] + (255,), width=style['width'])
        draw.text((x + 36, 154), label, fill=style['color'] + (255,), font=f_small)
    draw.text((left + 460, 154), '線・帯の濃さ：節目の重なり' if jp else 'Line / fill: price confluence', fill=(98, 110, 126, 255), font=f_small)
    draw.text((left, 174), ('直近%d本・価格帯は当日時点' if jp else 'Recent %d bars / levels as of signal date') % n, fill=ch_color + (255,), font=f_small)
    draw.text((text_left, 168), '価格・根拠 → チャート上の実際の位置' if jp else 'Prices / sources linked to chart', fill=(66, 78, 94, 255), font=f_small)
    draw.rounded_rectangle((1072, top - 4, width - 10, bottom + 10), radius=10, fill=(246, 248, 251, 255))

    for value in _price_ticks(min_p, max_p):
        y = y_at(value)
        draw.line((left, y, edge, y), fill=(231, 235, 241, 255), width=1)
        draw.text((7, y - 8), format(value,',.%df'%digits), fill=(98, 110, 126, 255), font=f_small)

    # Full channel fill and a white halo make its boundaries distinct from MAs.
    channel_mid = {i: mid + slope * (i - (n - 1)) for i in range(start, n + extend)} if mid is not None else {}
    if off > 0 and channel_mid:
        pts_up = [(x_at(i), y_at(m + off)) for i, m in channel_mid.items()]
        pts_lo = [(x_at(i), y_at(m - off)) for i, m in channel_mid.items()]
        pts_mid = [(x_at(i), y_at(m)) for i, m in channel_mid.items()]
        draw.polygon(pts_up + pts_lo[::-1], fill=(27, 119, 139, 23))
        for pts in (pts_up, pts_lo):
            draw.line(pts, fill=(255, 255, 255, 245), width=8)
            draw.line(pts, fill=ch_color + (255,), width=4)
        _dashed_poly(draw, pts_mid, ch_color + (190,), 2, dash=8, gap=6)
        for key, pts in (('upper', pts_up), ('lower', pts_lo)):
            style = _zone_style(_edge_strength(row, key))
            if style['strength'] == '強':
                draw.line(pts, fill=style['color'] + (255,), width=5)

    for z in zones:
        style = _zone_style(z.get('strength'))
        if z['high'] >= min_p and z['low'] <= max_p:
            yt, yb = y_at(min(z['high'], max_p)), y_at(max(z['low'], min_p))
            zone_left = x_at(start)
            draw.rectangle((zone_left, yt, edge, yb), fill=style['color'] + (style['alpha'],))
            if style['strength'] == '弱':
                _dashed_line(draw, zone_left, yt, edge, yt, style['color'] + (170,), 1, dash=4, gap=8)
                if z['high'] != z['low']:
                    _dashed_line(draw, zone_left, yb, edge, yb, style['color'] + (170,), 1, dash=4, gap=8)
            else:
                draw.line((zone_left, yt, edge, yt), fill=style['color'] + (205,), width=style['width'])
                draw.line((zone_left, yb, edge, yb), fill=style['color'] + (205,), width=style['width'])

    cw = max(3, min(11, int(chart_w / (n + extend) * .55)))
    for idx, b in enumerate(bars):
        x = x_at(idx)
        col = (UP_COLOR if b.close >= b.open else DN_COLOR) + (255,)
        draw.line((x, y_at(b.low), x, y_at(b.high)), fill=col, width=1)
        yo, yc = y_at(b.open), y_at(b.close)
        draw.rectangle((x - cw/2, min(yo,yc), x + cw/2, max(max(yo,yc),min(yo,yc)+2)), fill=col)

    closes = [b.close for b in all_bars]
    for period, col in ((5,(229,57,53)),(10,(30,136,229)),(20,(251,140,0)),(50,(67,160,71)),(100,(142,36,170))):
        vals = sma(closes, period)[-n:]
        # Split the visible curve instead of drawing through a clipped excursion.
        points = []
        for i, value in enumerate(vals):
            if value is not None and min_p <= value <= max_p:
                points.append((x_at(i), y_at(value)))
            else:
                if len(points)>1: draw.line(points, fill=col+(210,), width=2)
                points=[]
        if len(points)>1: draw.line(points, fill=col+(210,), width=2)
    if touch_info is None and off > 0 and n >= length:
        touch_info = touches(bars, Channel(length=length,mid=mid,slope=slope,dev=0,max_abs=0,pct_off=0,off=off,upper=upper,lower=lower))
    if touch_info:
        for offsets, side, col in ((touch_info.dn_offsets,'lower',DN_COLOR),(touch_info.up_offsets,'upper',UP_COLOR)):
            for offset in offsets:
                idx=n-1-offset
                if 0<=idx<n:
                    x=x_at(idx); y=y_at(bars[idx].low)+8 if side=='lower' else y_at(bars[idx].high)-8
                    draw.ellipse((x-5,y-5,x+5,y+5),fill=col+(255,),outline='white',width=2)
    if row.get('c_fired'):
        x=x_at(n-1)
        if row.get('c_side')=='LONG':
            y=y_at(bars[-1].low)+22
            draw.polygon([(x,y-10),(x-8,y+4),(x+8,y+4)],fill=DN_COLOR+(255,))
        else:
            y=y_at(bars[-1].high)-22
            draw.polygon([(x,y+10),(x-8,y-4),(x+8,y-4)],fill=UP_COLOR+(255,))

    # Every leader begins at the actual chart price, on its single y scale.
    # A merged zone retains individual anchors for each of its source prices.
    positions = _stack_positions(annotations,y_at,top+6,bottom-4,gap=12)
    for entry,label_top in zip(annotations,positions):
        color=entry['color']
        links = entry.get('source_links') or [dict(value=entry['value'], text_offset=0, offset=entry.get('offset'))]
        for link in links:
            actual_y=y_at(link['value'])
            offset=link.get('offset')
            idx=n-1-offset if offset is not None and 0 <= offset < n else n-1
            anchor_x=x_at(idx)
            _dashed_line(draw,anchor_x,actual_y,edge,actual_y,color+(180,),1,dash=6,gap=5)
            draw.ellipse((anchor_x-3,actual_y-3,anchor_x+3,actual_y+3),fill=color+(255,),outline='white',width=1)
            target_y=label_top+link['text_offset']+9
            draw.line([(edge,actual_y),(edge+10,actual_y),(text_left-12,target_y),(text_left-6,target_y)],fill=color+(220,),width=1)
        if entry.get('strength')=='強':
            draw.rounded_rectangle((text_left-5,label_top-2,width-16,label_top+entry['height']),radius=5,fill=(255,242,211,255))
        line_y=label_top
        for line in entry['label_lines']:
            draw.text((text_left,line_y),line,fill=color+(255,),font=f_small);line_y+=20
        if entry.get('source_links'):
            for link in entry['source_links']:
                for line in link['lines']:
                    draw.text((text_left,line_y),line,fill=(72,88,109,255),font=f_small);line_y+=20
        else:
            for line in entry['detail_lines']:
                draw.text((text_left,line_y),line,fill=(91,104,123,255),font=f_small);line_y+=20

    _draw_volume(draw,row,all_bars,bars,x_at,left,edge,volume_top,volume_bottom,cw,f_small)
    step=max(1,n//7)
    for idx in range(0,n,step):
        draw.text((x_at(idx)-17,volume_bottom+10),bars[idx].date[5:],fill=(98,110,126,255),font=f_small)
    draw.text((left,height-35),'MA: 5 red / 10 blue / 20 orange / 50 green / 100 purple | dots: channel reactions',fill=(113,126,141,255),font=f_small)
    buf=io.BytesIO();img.save(buf,format='PNG',optimize=True)
    return buf.getvalue()


def _zone_style(strength):
    if strength=='強':
        return dict(strength='強',color=(174,112,8),alpha=55,width=4)
    if strength=='中':
        return dict(strength='中',color=(49,113,167),alpha=30,width=2)
    return dict(strength='弱',color=(113,126,141),alpha=13,width=1)


def _edge_strength(row,side):
    reason=str(row.get(side+'_reason') or '')
    for strength in ('強','中','弱'):
        if '［'+strength+'］' in reason:
            return strength
    return '-'


def _focus_bounds(row,bars,extend=10):
    values=[v for b in bars for v in (b.high,b.low)]
    upper,lower,mid=row.get('ch_upper'),row.get('ch_lower'),row.get('ch_mid')
    if upper is not None and lower is not None and mid is not None:
        off=(upper-lower)/2
        start=max(0,len(bars)-int(row.get('ch_len') or 30))
        for idx in (start,len(bars)-1+extend):
            center=mid+row['ch_slope']*(idx-(len(bars)-1))
            values.extend([center-off,center+off])
    if row.get('price') is not None: values.append(row['price'])
    # All labelled prices share the candle scale, including distant levels.
    for zone in row.get('levels') or []:
        values.extend([zone['low'], zone['high']])
        for source in zone.get('sources', []):
            values.extend([source['low'], source['high']])
    low,high=min(values),max(values)
    pad=max((high-low)*.10,abs(high)*.01,.01)
    return low-pad,high+pad


def _price_ticks(low, high, count=5):
    import math
    raw=(high-low)/count
    base=10**math.floor(math.log10(raw))
    step=next(m*base for m in (1,2,2.5,5,10) if m*base >= raw)
    first=math.ceil(low/step)
    last=math.floor(high/step)
    return [i*step for i in range(first,last+1)]


def _stack_positions(entries,y_at,top,bottom,heights=None,gap=10):
    heights=heights or [e['height'] for e in entries]
    positions=[]
    for i,entry in enumerate(entries):
        floor=top if i==0 else positions[-1]+heights[i-1]+gap
        positions.append(max(y_at(entry['value'])-8,floor))
    for i in range(len(entries)-1,-1,-1):
        ceiling=bottom-heights[i] if i==len(entries)-1 else positions[i+1]-heights[i]-gap
        positions[i]=min(positions[i],ceiling)
    return positions


def _volume_data(row,bars,period=20):
    return observations.volume_data(row,bars,period)


def _draw_volume(draw,row,all_bars,bars,x_at,left,edge,top,bottom,cw,font):
    data=_volume_data(row,all_bars)
    vols=data['volumes'][-len(bars):]; means=data['means'][-len(bars):]
    scale=max([1.0]+[v for v in vols+means if v is not None])*1.10
    y_at=lambda v: bottom-v/scale*(bottom-top)
    for k in range(4):
        y=top+(bottom-top)*k/3
        draw.line((left,y,edge,y),fill=(231,235,241,255),width=1)
    for idx,(bar,vol) in enumerate(zip(bars,vols)):
        if vol is None: continue
        color=UP_COLOR if bar.close>=bar.open else DN_COLOR
        alpha=240 if idx==len(bars)-1 else 100
        draw.rectangle((x_at(idx)-cw/2,y_at(vol),x_at(idx)+cw/2,bottom),fill=color+(alpha,))
    avg_color=(100,116,139)
    points=[(x_at(i),y_at(v)) for i,v in enumerate(means) if v is not None]
    if len(points)>=2: _dashed_poly(draw,points,avg_color+(255,),2,dash=6,gap=5)
    jp=bool(config.CHART_FONT_PATH)
    draw.text((left,top-28),'出来高 / 点線：20日平均（当日含む）' if jp else 'Volume / dashed: 20-day mean (includes today)',fill=(91,104,123,255),font=font)
    draw.rounded_rectangle((1072,top-2,1590,bottom+12),radius=8,fill=(246,248,251,255))
    entries=[]
    value_font=_font(20)
    if data['today'] is not None:
        color=UP_COLOR if bars[-1].close>=bars[-1].open else DN_COLOR
        entries.append(dict(value=data['today'],label=('今日 ' if jp else 'Today ')+format(data['today'],',.0f')+(' 株' if jp else ''),color=color,height=30))
    if data['average'] is not None:
        entries.append(dict(value=data['average'],label=('20日平均 ' if jp else '20d mean ')+format(data['average'],',.0f')+(' 株' if jp else ''),color=avg_color,height=30))
    entries.sort(key=lambda e:e['value'],reverse=True)
    positions=_stack_positions(entries,y_at,top+6,bottom-32,gap=8)
    for entry,label_top in zip(entries,positions):
        y=y_at(entry['value']);color=entry['color']
        if entry['value']==data['average']:
            _dashed_line(draw,x_at(len(bars)-1),y,edge,y,color+(240,),2,dash=6,gap=5)
        draw.line([(edge,y),(1050,y),(1090,label_top+9)],fill=color+(240,),width=1)
        draw.text((1100,label_top),entry['label'],fill=color+(255,),font=value_font)
    if data['today'] is None:
        draw.text((1100,top+8),'今日：未取得' if jp else 'Today: unavailable',fill=avg_color+(255,),font=value_font)
    if data['average'] is None:
        draw.text((1100,top+48),'20日平均：データ不足' if jp else '20d mean: insufficient history',fill=avg_color+(255,),font=font)
    ratio='-' if data['ratio'] is None else '%.2fx'%data['ratio']
    draw.text((1100,bottom-20),('平均比 ' if jp else 'vs mean ')+ratio,fill=(91,104,123,255),font=font)


def _signed(value):
    return "-" if value is None else "%+.1f" % float(value)


def _short_reason(text):
    if config.CHART_FONT_PATH:
        return text
    # Keep the useful source names with the default Latin-only font.
    import re
    text = text.replace("＋", " + ").replace("キリ番", "Round ")
    text = re.sub(r"([\d/]+)日実体高値", r"BodyHigh\1", text)
    text = re.sub(r"([\d/]+)日実体安値", r"BodyLow\1", text)
    text = re.sub(r"大商い日実体(\d+)〜(\d+)日", r"MaxVolBody\1-\2", text)
    text = re.sub(r"直近(\d+)日出来高帯", r"VolumeZone\1", text)
    text = re.sub(r"(\d+)〜(\d+)日出来高帯", r"VolumeZone\1-\2", text)
    text = text.replace("倍", "x").replace("［強］", " [S]").replace("［中］", " [M]").replace("［弱］", " [W]")
    return _ascii(text)


def _dashed_line(draw, x1, y1, x2, y2, fill, width=1, dash=8, gap=5):
    import math
    total = math.hypot(x2 - x1, y2 - y1)
    if total == 0:
        return
    ux, uy = (x2 - x1) / total, (y2 - y1) / total
    pos = 0.0
    while pos < total:
        end = min(pos + dash, total)
        draw.line((x1 + ux * pos, y1 + uy * pos, x1 + ux * end, y1 + uy * end), fill=fill, width=width)
        pos = end + gap


def _dashed_poly(draw, pts, fill, width=1, dash=8, gap=5):
    for i in range(1, len(pts)):
        _dashed_line(draw, pts[i - 1][0], pts[i - 1][1], pts[i][0], pts[i][1], fill, width, dash, gap)


def _fmt(v: Any, digits: int) -> str:
    if v is None:
        return "-"
    try:
        return ("%." + str(digits) + "f") % float(v)
    except (TypeError, ValueError):
        return str(v)


def _ascii(text: str) -> str:
    """既定フォントは日本語を描けないので、フォント未設定なら英数字だけ残す。"""
    if config.CHART_FONT_PATH:
        return text
    return "".join(ch for ch in text if ord(ch) < 128).strip()


def _wrap_text(draw, text, font, max_width):
    if not text:
        return []
    lines = [""]
    for char in text:
        if lines[-1] and draw.textlength(lines[-1] + char, font=font) > max_width:
            lines.append("")
        lines[-1] += char
    return lines


def _setup_status(row, jp):
    short = row.get('c_side') == 'SHORT'
    slope = row.get('ch_slope')
    direction = '-' if slope is None else ('上向きの枠で空売り' if short and slope > 0 else '下向きの枠で買い' if not short and slope < 0 else '下降での戻り売り' if short and slope < 0 else '上昇での押し目' if not short and slope > 0 else '横ばいの枠')
    if not jp:
        direction = ('Rising channel' if slope > 0 else 'Falling channel' if slope < 0 else 'Flat channel') if slope is not None else '-'
    price, open_, high, low = (row.get(k) for k in ('price','open','high','low'))
    marks=[]
    if price is not None and open_ is not None and (price < open_ if short else price > open_):
        marks.append(('陰線' if short else '陽線') if jp else ('bear candle' if short else 'bull candle'))
    if all(v is not None for v in (price,high,low)) and (high == low or ((price-low)/(high-low) <= .5 if short else (price-low)/(high-low) >= .5)):
        marks.append(('下半分' if short else '上半分') if jp else ('lower half' if short else 'upper half'))
    candle = '・'.join(marks) if marks else ('足の確認なし' if jp else 'candle unconfirmed')
    pos=row.get('pos_pct')
    location = ('上抜け中' if pos is not None and pos > 100 else '下抜け中' if pos is not None and pos < 0 else '枠内') if jp else ('above channel' if pos is not None and pos > 100 else 'below channel' if pos is not None and pos < 0 else 'inside channel')
    if row.get('c_kind') == 'spring':
        location = ('上抜けから枠内復帰' if short else '下抜けから枠内復帰') if jp else 'back inside channel'
    return ' | '.join((direction,candle,location))


def _source_link(source, bars, digits):
    value=source['mid']
    offset=None
    keys=source.get('keys') or []
    # Body extrema exclude the current candle, exactly as Pine does.
    body=next((k for k in keys if k.startswith('body_')),None)
    if body and bars:
        period=int(body.rsplit('_',1)[1])
        for i in range(1,min(period,len(bars)-1)+1):
            bar=bars[-1-i]
            actual=max(bar.open,bar.close) if 'high' in body else min(bar.open,bar.close)
            if abs(actual-value) <= max(1e-8,abs(value)*1e-10):
                offset=i
                break
    elif keys and keys[0].startswith('ma'):
        offset=0
    number=format(source['low'],',.%df'%digits)
    if source['high'] != source['low']:
        number+='–'+format(source['high'],',.%df'%digits)
    text=_short_reason(source['label'])
    if source.get('family') != 'round':
        text+=' '+number
    if body and offset is not None:
        text+=' ('+bars[-1-offset].date[5:].replace('-','/')+')'
    return dict(value=value,text=text,offset=offset,keys=keys)


def _price_annotations(row, bars=()):
    price = row.get("price")
    digits = 0 if (row.get("currency") or "JPY") == "JPY" else 2
    ccol = CLASS_COLOR.get(row.get("base_class"), CLASS_COLOR["directionless"])
    entries = []
    for key, jp, en in (("ch_upper", "上端", "UPPER"), ("ch_mid", "中心", "MID"), ("ch_lower", "下端", "LOWER")):
        value = row.get(key)
        if value is None:
            continue
        label = jp if config.CHART_FONT_PATH else en
        distance = "" if not price else " (%+.1f%%)" % ((value / price - 1) * 100)
        reason = row.get("upper_reason" if key == "ch_upper" else "lower_reason") if key != "ch_mid" else ""
        strength = _edge_strength(row, "upper" if key == "ch_upper" else "lower") if key != "ch_mid" else None
        count = len([p for p in (reason or "").split("［")[0].split("＋") if p.strip()])
        badge = ""
        if strength and strength != "-":
            grade = strength if config.CHART_FONT_PATH else {"強":"S","中":"M","弱":"W"}[strength]
            badge = " [%s%s]" % (grade, ("・重なり%d件" if config.CHART_FONT_PATH else "; %d sources") % count if count else "")
        color = _zone_style(strength)["color"] if strength and strength != "-" else ccol
        detail=_short_reason(reason or "")
        edge_items=evidence.edge_candidates(row)[0 if key=='ch_upper' else 1] if key!='ch_mid' else []
        if edge_items:
            detail=''
        entries.append(dict(value=value, label=label + " " + format(value,',.%df'%digits) + distance + badge, detail=detail, color=color, channel=True, strength=strength, short_label=label))
        # A nearby source has its own price. Never pin its label to the channel
        # boundary, or imply that a passed body high is overhead resistance.
        for source in edge_items:
            link=_source_link(source,bars,digits)
            detail=('上端付近の目印' if key=='ch_upper' else '下端付近の目印') if config.CHART_FONT_PATH else ('Near upper edge' if key=='ch_upper' else 'Near lower edge')
            if price and any(k.startswith('body_high') for k in source.get('keys',[])) and price > source['high']:
                detail+=' / '+('現在値はこの高値より上' if config.CHART_FONT_PATH else 'current price above this high')
            entries.append(dict(value=source['mid'],label=link['text'],detail=detail,
                                offset=link['offset'],color=color,strength=strength,edge_source=True))
    if price:
        entries.append(dict(value=price, label=("現在値 " if config.CHART_FONT_PATH else "NOW ") + format(price,',.%df'%digits), detail="pos %s%%" % _fmt(row.get("pos_pct"), 0), color=(2, 132, 199), current=True, short_label="現在値" if config.CHART_FONT_PATH else "NOW"))
    names = {"in_up": "枠内", "in_down": "枠内", "out_up": "抜けた先", "out_down": "割れた先"} if config.CHART_FONT_PATH else {"in_up": "IN", "in_down": "IN", "out_up": "ABOVE", "out_down": "BELOW"}
    for zone in row.get("levels") or []:
        up = zone.get("side") == "up"
        nearest = zone["low"] if up else zone["high"]
        distance = "" if not price else " (%+.1f%%)" % ((nearest / price - 1) * 100)
        strength = zone.get("strength", "-") if config.CHART_FONT_PATH else {"弱": "W", "中": "M", "強": "S"}.get(zone.get("strength"), "-")
        count = zone.get("family_count") or zone.get("match_count") or len([part for part in (zone.get("label_text") or "").split("＋") if part.strip()])
        source_count = (("・%d系統" if config.CHART_FONT_PATH else "; %d families") % count) if count else ""
        span=format(zone['low'],',.%df'%digits)
        if zone['high'] != zone['low']:
            span+='–'+format(zone['high'],',.%df'%digits)
        links=[_source_link(source,bars,digits) for source in sorted(zone.get('sources',[]),key=lambda s:s['mid'],reverse=True)]
        entries.append(dict(value=(zone["low"] + zone["high"]) / 2,
                            label="%s %s%s [%s%s]" % (names.get(zone.get("zone"), "LEVEL"),span,distance,strength,source_count),
                            detail=_short_reason(zone.get("label_text") or ""),source_links=links,
                            color=_zone_style(zone.get("strength"))["color"], strength=zone.get("strength")))
    return sorted(entries, key=lambda e: e["value"], reverse=True)
