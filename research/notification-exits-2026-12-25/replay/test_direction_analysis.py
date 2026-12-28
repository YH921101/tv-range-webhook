import unittest
from direction_analysis import direction, metrics


class DirectionChecks(unittest.TestCase):
    def test_absolute_atr_does_not_imply_upward_direction(self):
        row = dict(ch_slope='-24.28', slope_atr='0.12')
        self.assertEqual(direction(row), '下向き')
        self.assertEqual(direction(row, True), '下向き')

    def test_recorded_flat_threshold_and_zero(self):
        row = dict(ch_slope='1', slope_atr='0.10')
        self.assertEqual(direction(row), '上向き')
        self.assertEqual(direction(row, True), 'ほぼ横ばい')
        self.assertEqual(direction(dict(ch_slope='0', slope_atr='0')), '傾きゼロ')
        self.assertEqual(direction(dict(ch_slope='', slope_atr='0.2')), '未取得')

    def test_positive_rate_excludes_flat_and_median_retains_loss(self):
        actual = metrics([-100, 0, 0, 1])
        self.assertEqual(actual['win_pct'], 25)
        self.assertEqual(actual['median'], 0)
        self.assertEqual(actual['mean'], -24.75)


if __name__ == '__main__':
    unittest.main()
