"""Tests for price confluence, one price scale, and volume MA20."""
import io
import unittest
from unittest.mock import patch
from PIL import ImageDraw
from app import chart, config
from app.indicators import Bar


def bars(n=35,volume=200):
    return [Bar('2026-12-01',99,102,98,100,volume) for _ in range(n)]


class ChartReadabilityTests(unittest.TestCase):
    def test_average_uses_twenty_bars_including_pine_today(self):
        values=bars(25)
        values[0]=Bar('old',99,102,98,100,999999)
        values[-1]=Bar('today',99,102,98,100,800)
        result=chart._volume_data({'volume':100},values)
        self.assertEqual(result['today'],100)
        self.assertEqual(result['average'],195)
        self.assertEqual(result['means'][-2],200)
        self.assertAlmostEqual(result['ratio'],100/195)

    def test_zero_today_is_not_replaced_by_yahoo_volume(self):
        result=chart._volume_data({'volume':0},bars())
        self.assertEqual(result['today'],0)
        self.assertEqual(result['average'],190)
        self.assertEqual(result['ratio'],0)

    def test_average_not_fabricated_with_short_history(self):
        result=chart._volume_data({},bars(19))
        self.assertIsNone(result['average'])
        self.assertTrue(all(v is None for v in result['means']))

    def test_volume_uses_candle_when_pine_value_missing(self):
        result=chart._volume_data({},bars())
        self.assertEqual(result['today'],200)
        self.assertEqual(result['average'],200)
        self.assertEqual(result['ratio'],1)

    def test_gold_and_line_weight_distinguish_strong_evidence(self):
        strong=chart._zone_style('強');medium=chart._zone_style('中');weak=chart._zone_style('弱')
        self.assertGreater(strong['width'],medium['width'])
        self.assertGreater(medium['width'],weak['width'])
        self.assertGreater(strong['alpha'],medium['alpha'])
        self.assertGreater(medium['alpha'],weak['alpha'])
        self.assertGreater(strong['color'][0],strong['color'][2])
        self.assertGreater(medium['color'][2],medium['color'][0])

    def test_band_strength_does_not_inherit_overall_confidence(self):
        row=dict(price=100,ch_upper=110,ch_mid=100,ch_lower=90,confidence='強',
                 upper_reason='5MA［弱］',lower_reason='20MA＋50MA＋実体［強］')
        entries=chart._price_annotations(row)
        upper=next(e for e in entries if e.get('short_label') in ('UPPER','上端'))
        lower=next(e for e in entries if e.get('short_label') in ('LOWER','下端'))
        self.assertEqual(upper['strength'],'弱')
        self.assertEqual(lower['strength'],'強')
        self.assertIn('3',lower['label'])

    def test_far_levels_are_included_on_the_candle_price_scale(self):
        row=dict(price=100,ch_upper=110,ch_mid=100,ch_lower=90,ch_slope=.1,ch_len=30)
        plain=chart._focus_bounds(row,bars())
        far=dict(row,levels=[dict(low=500,high=510,side='up',strength='強')])
        expanded=chart._focus_bounds(far,bars())
        self.assertLess(expanded[0],plain[0])
        self.assertGreater(expanded[1],510)

    def test_volume_text_and_mean_curve_are_drawn(self):
        from PIL import Image
        image=Image.new('RGB',(1600,400),'white')
        draw=ImageDraw.Draw(image,'RGBA')
        written=[]
        original_text=ImageDraw.ImageDraw.text
        def record(self,xy,text,*args,**kwargs):
            written.append(text)
            return original_text(self,xy,text,*args,**kwargs)
        with patch.object(config,'CHART_FONT_PATH',''),patch.object(ImageDraw.ImageDraw,'text',record),patch.object(chart,'_dashed_poly',wraps=chart._dashed_poly) as curve:
            chart._draw_volume(draw,{'volume':100},bars(),bars(),lambda i:76+i*20,76,1030,50,250,6,chart._font(16))
        self.assertTrue(any('Today 100' in text for text in written))
        self.assertTrue(any('20d mean 195' in text for text in written))
        self.assertTrue(curve.called)
        points=curve.call_args.args[1]
        self.assertEqual(len(points),16)
        self.assertGreater(points[-1][1],points[-2][1])


if __name__=='__main__':
    unittest.main()
