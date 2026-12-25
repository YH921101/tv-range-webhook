"""Regression cases for misleading confluence and source-price alignment."""
import io
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw
from app import chart, config, evidence, levels
from app.indicators import Bar


class ConfluenceTests(unittest.TestCase):
    def test_nested_highs_and_lows_are_one_price_observation_each(self):
        row=dict(price=100,ch_upper=100,ch_lower=90,atr=4,
                 body_high_20=100,body_high_40=100,body_high_60=100,
                 body_low_20=90,body_low_40=90,body_low_60=90)
        up,down,us,ds=evidence.reasons_for_edges(row)
        self.assertEqual((us,ds),(2,2))
        self.assertEqual(up,'20/40/60日実体高値')
        self.assertEqual(down,'20/40/60日実体安値')

    def test_ma_family_alone_cannot_make_a_strong_price_zone(self):
        row=dict(price=100,ch_upper=100,ch_lower=90,atr=4,
                 ma5=100,ma10=100,ma20=100,ma50=100,ma100=100)
        score=evidence.reasons_for_edges(row)[2]
        self.assertEqual(score,2)
        self.assertEqual(evidence.strength_label(score),'弱')

    def test_centre_ma_is_not_both_edges_of_a_narrow_channel(self):
        row=dict(price=100,ch_upper=102,ch_lower=98,atr=1,ma5=100)
        self.assertEqual(evidence.reasons_for_edges(row),('', '', 0, 0))

    def test_broad_body_range_is_not_two_independent_edge_confirmations(self):
        row=dict(price=100,ch_upper=102,ch_lower=98,atr=1,
                 vz1_low=97,vz1_high=103,vz1_ratio=2)
        self.assertEqual(evidence.reasons_for_edges(row),('', '', 0, 0))

    def test_edge_reasons_and_interior_levels_use_the_same_proximity(self):
        row=dict(price=4280,ch_upper=4287.86,ch_lower=4015.85,atr=91.90,ma5=4189.2,
                 body_high_20=4252,body_high_40=4252,body_high_60=4252,round_down=4000)
        up,_,score,_=evidence.reasons_for_edges(row)
        self.assertNotIn('5MA',up)
        self.assertEqual(score,2)
        zones=levels.build(row)
        self.assertTrue(any(z['low']==z['high']==4189.2 for z in zones))
        self.assertFalse(any('実体高値' in z['label_text'] for z in zones))

    def test_a_point_does_not_acquire_an_invented_price_range(self):
        row=dict(price=4280,ch_upper=4288,ch_lower=4016,atr=92,round_up=5000)
        zone=levels.build(row)[0]
        self.assertEqual((zone['low'],zone['high']),(5000,5000))

    def test_verification_and_shape_do_not_change_confluence_score(self):
        row=dict(price=100,ch_upper=100,ch_lower=90,atr=4,ma5=100,c_side='SHORT')
        score=evidence.reasons_for_edges(row)[2]
        first=evidence.confidence(row,score,0)
        second=evidence.confidence(dict(row,verify_status='match',touch_up=10,stability=1,above_ma100=0),score,0)
        self.assertEqual(first,second)
        self.assertEqual(first['score'],2)

    def test_missing_evidence_is_explicitly_unavailable(self):
        result=evidence.confidence(dict(c_side='SHORT',stability=1,verify_status='match'))
        self.assertEqual(result['label'],'未取得')
        self.assertIsNone(result['score'])


class DirectLeaderTests(unittest.TestCase):
    def sample(self):
        bars=[Bar('2026-12-%02d'%(i+1),100,102,98,100,1000) for i in range(25)]
        bars[-6]=Bar('2026-12-20',95,98,94,97,1000)
        source_ma=dict(low=94,high=94,mid=94,label='50MA',keys=['ma50'],family='ma',score=2)
        source_low=dict(low=95,high=95,mid=95,label='20日実体安値',keys=['body_low_20'],family='body',score=2)
        zone=dict(low=94,high=95,side='down',zone='out_down',strength='中',
                  label_text='50MA＋20日実体安値',sources=[source_ma,source_low],family_count=2)
        row=dict(price=100,ch_upper=110,ch_mid=105,ch_lower=100,ch_slope=0,ch_len=20,
                 levels=[zone],ma50=94,body_low_20=95)
        return row,bars

    def test_merged_zone_keeps_each_source_price_and_actual_body_day(self):
        row,bars=self.sample()
        with patch.object(config,'CHART_FONT_PATH',''):
            entries=chart._price_annotations(row,bars)
        zone=next(e for e in entries if e.get('source_links'))
        links=zone['source_links']
        self.assertEqual([(x['value'],x['offset']) for x in links],[(95,5),(94,0)])

    def test_rendered_leaders_start_on_the_candle_price_scale(self):
        row,bars=self.sample()
        connectors=[]
        original=ImageDraw.ImageDraw.line
        def record(self,xy,*args,**kwargs):
            if isinstance(xy,list) and len(xy)==4 and xy[0][0]==1030:
                connectors.append(xy)
            return original(self,xy,*args,**kwargs)
        with patch.object(config,'CHART_FONT_PATH',''),patch.object(ImageDraw.ImageDraw,'line',record):
            im=Image.open(io.BytesIO(chart.render_png(row,bars)))
        low,high=chart._focus_bounds(row,bars)
        bottom=im.height-298
        price_y=lambda price:bottom-(price-low)/(high-low)*(bottom-190)
        for value in (94,95,100,105,110):
            self.assertTrue(any(abs(c[0][1]-price_y(value))<1e-7 for c in connectors),value)

    def test_nearby_body_high_has_its_own_price_and_not_the_channel_price(self):
        row=dict(price=101,ch_upper=102,ch_lower=90,ch_mid=96,atr=3,
                 upper_reason='20/40/60日実体高値［弱］',body_high_20=100.8,
                 body_high_40=100.8,body_high_60=100.8)
        entries=chart._price_annotations(row)
        upper=next(e for e in entries if e.get('channel') and e['value']==102)
        source=next(e for e in entries if e.get('edge_source'))
        self.assertEqual(source['value'],100.8)
        self.assertNotIn('100.8',upper['label'])


if __name__=='__main__':
    unittest.main()
