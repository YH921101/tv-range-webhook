import io
import unittest
from PIL import Image
from app import chart, formatting
from app.indicators import Bar

class ChartNotificationTests(unittest.TestCase):
    def test_spatial_data_remains_when_image_is_unavailable(self):
        row=dict(price=4280, ch_upper=4288, ch_mid=4152, ch_lower=4016, confidence_detail='evidence', cautions='volume low', verify_status='mismatch')
        full=formatting.realtime_message(row)
        compact=formatting.realtime_message(row, chart_available=True)
        self.assertIn('4,288', full)
        self.assertNotIn('4,288', compact)
        self.assertIn('volume low', compact)
        self.assertIn('再計算', compact)
        self.assertIn('evidence', compact)

    def test_distant_zone_is_visible_at_its_price(self):
        bars=[Bar('2026-12-01',100,102,98,101,1000) for _ in range(30)]
        row=dict(price=101,ch_upper=105,ch_lower=95,ch_mid=100,ch_slope=0,ch_len=30,levels=[dict(low=118,high=120,side='up',zone='out_up',strength='中',label_text='Round 120')])
        im=Image.open(io.BytesIO(chart.render_png(row,bars)))
        self.assertEqual(im.width,1600)
        self.assertGreaterEqual(im.height,1000)
        # Distant levels now belong to the same price scale as the candles.
        low, high = chart._focus_bounds(row,bars)
        self.assertLess(low,95)
        self.assertGreater(high,120)
        price_bottom=im.height-298
        zone_y=round(price_bottom-(119-low)/(high-low)*(price_bottom-190))
        r,g,b=im.getpixel((700,zone_y))
        self.assertGreater(b,r+10)

if __name__=='__main__':
    unittest.main()
