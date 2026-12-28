# 再集計用コード

Python 3.10以上・標準ライブラリのみ。通信・DB・注文・通知の機能はない。元の検算済み`engine.py`と`policy_engine.py`を同梱し、ディレクトリに依存しない再集計入口を追加した。元の取得・スクリーニング・指数分析一式を移植したものではない。

## 個別入力なしで確認

リポジトリのルートで実行する。

```bash
python -m unittest discover -s research/notification-exits-2026-12-25/replay -p 'test_*.py'
python research/notification-exits-2026-12-25/replay/replay.py --check-package
```

前者は執行・費用・空売りの符号・分割決済などの合成データテスト、後者はGitに保存したファイルのSHA-256確認。原本の凍結時ハッシュは改行を含むバイト列に対する値なので、snapshots/は.gitattributesで改行変換を無効にしている。

## 元の507件を再計算

個別入力は[DATA_MANIFEST.md](../DATA_MANIFEST.md)に記載したローカルファイルに保存。入力を使える環境で次のように実行する。出力は集計だけ。元の計画・選定結果・保存成績は書き換えない。

```bash
python research/notification-exits-2026-12-25/replay/replay.py \
  --input /path/to/handoff-replay-input.private.json \
  --output /tmp/exit-replay.csv \
  --verify-snapshot
```

PowerShellでは1行で実行する。`--verify-snapshot`は13案×4区分×3費用の156群、10指標ずつを保存済み成績と照合する。別の新しい期間を計算する際はこのオプションを外し、元のスナップショットとは別に保存する。

初回11案はcandidate-plan.json、結果を見た後の2案は別specに保存。50/50案は現行相当と中心全量の固定半量合成。費用変更で都合よく決済日が変わらないよう、baseの建値基準で決済経路を固定し、同じ経路へ3費用を適用する。

## 入力形式

トップレベルは`schema_version: 1`、`as_of: "YYYY-MM-DD"`、`records`の配列。各通知は次のキーを持つ。

| キー | 意味 |
|---|---|
| market | 日本株 / 米国株 |
| side | 買い / 空売り |
| signal_date | 通知の市場日付 |
| target | 通知時に固定した反対端価格 |
| stop | 通知時に固定した同じ側の端価格 |
| midpoint | 通知時に固定した中心価格 |
| bars | 通知の翌営業日から21営業日のdate/open/high/low/close |
| dividends | 権利落ち日dateと1株当たりamountの配列。該当なしは[] |

すべて株価・配当の単位と調整基準をそろえる。最終21本目は寄り価格が必要。入出力の数値`*_pct`は百分率の値（1.5は1.5%）。通知ID・銘柄・個別損益の公開は不要で、標準出力にも出さない。

この入口は、配信確認・初期期間除外・期間中分割銘柄除外・取引カレンダー照合・通知の到着が建てる寄り前かの検査を**上流で済ませた主比較データ**を受け取る。欠損日を詰めて21本にすることや、早く決済できた例だけ採ることはしない。入力の原本性をこのスクリプトだけで証明するものではない。

将来の新しい期間の成績を計算しても、借株在庫・実料率・日中の板や指値の約定順序・税・口座資金制約の検証は別途必要。発表済みの過去データを再計算して、未使用期間の独立検証とは呼ばない。

## 方向別の追加分析

`direction_analysis.py`は保存済み個別台帳を通知時の符号付き傾きで分け直す。新たな約定計算・データ取得はしない。全方向で重複建玉を処理してから分割し、符号だけの分類と0.10 ATR/日以下をほぼ横ばいにした分類を両方出す。入力は公開Gitに含まない。

次はローカル作業領域の`outputs/`を起点にした例。クラウドでは入力を用意した実際のパスへ置き換える。PowerShellは1行にまとめる。

```bash
python research/notification-exits-2026-12-25/replay/direction_analysis.py \
  --plan research/notification-exits-2026-12-25/snapshots/direction-review/direction-plan.json \
  --features /private/outputs/results-review/features-source/features.csv \
  --trades /private/outputs/exit-search/candidate-trades.csv \
           /private/outputs/exit-search/half-mix-trades.csv \
           /private/outputs/exit-search/center-limit3-trades.csv \
  --benchmarks /private/outputs/execution-review/benchmark-pairs.csv \
  --descriptive /private/outputs/results-review/notification-analysis-detail.csv \
  --output /tmp/direction-review
```

主比較507件が全4案・3費用で一致することを検査する。方向の欠損を落とさず別群とし、未決済を完了結果に混ぜない。`direction-plan.json`の隣にある`.sha256`で元の分類条件を確認する。初期の時期分離による候補選定は更新しない。
