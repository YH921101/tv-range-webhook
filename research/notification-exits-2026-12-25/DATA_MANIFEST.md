# データの範囲と再現

## GitHubだけでできること

買い・空売りの全13案・3費用条件の比較、平均・中央値・勝率・損失側、時期分離、重複建玉回避、品質・信頼度・地合い分析を読むことができる。集計表・固定した条件・検算結果と、外部通信しない計算エンジンを保存した。Gitの通常ファイルなのでActions artifactの保管期限には依存しない。[artifactの保存期間の説明](https://docs.github.com/en/actions/tutorials/store-and-share-data)

## 通知の選別

通知日2026-09-28〜2026-12-25。previewを除く、c_fired=1、deliveredがrealtime/both/digestの送信記録がある確定C通知。同じ通知がリアルタイムとまとめの両方に出ても1件。稼働初期2026-09-14〜09-27を除外。

期間内821件から、期間中分割等の10銘柄29件・通知日足なし12件・参照日足不備5件を除き775件（296銘柄）。63市場日付・13週の保存分であり、10日間だけのデータではない。全運用期間・全ウォッチ銘柄を網羅した保証はなく、保存済みの配信通知が対象。

費用前10日後の母集団726件、15日後699件、20日後526件。費用込み主比較では21本目の寄りが全員分必要なので507件（日本買い191・日本空売り171・米国買い84・米国空売り61）。将来の早期決済結果を見て採用した母集団ではない。後発268件は主比較から外し、未建て・未決済も別台帳に残した。

2件の欠損日足は公開画面で実際に観測したOHLCで補い、原本を保存している。推定・前日値補完は行っていない。日経225連動ETF1321は期間中分割があるため比較対象から除外。TOPIX連動1306、SPY、QQQを使用。QQQはNASDAQ100で、費用前のNASDAQ総合とは異なる。

## 個別入力の保管場所

以下はこのデスクトップの作業フォルダを起点とする相対パス。公開Gitには含めていない。クラウドからこのパスを読むことはできず、同一の歴史データの完全再計算には、これらの入力を利用可能な実行環境へ用意する必要がある。集計から個別通知を復元することはできない。

| ローカルの相対パス | 内容 |
|---|---|
| outputs/data-sample-audit/raw/signals.json | 保存通知の照合用原本 |
| outputs/notification-list/list-data.json | 採用775件、通知時株価・日時・売買・品質・信頼度等 |
| outputs/notification-list/discord-notification-results.xlsx | 個別通知一覧。通知時株価と通貨を収録 |
| outputs/notified-analysis/references/ | 銘柄ごとの日足・配当・分割原本 |
| outputs/results-review/benchmarks/ | 指数価格と照合原本 |
| outputs/results-review/features-source/features.csv | 通知時の13特徴量 |
| outputs/execution-review/etf-references/ | 比較ETFの価格原本 |
| outputs/execution-review/observed-price-patches.json | 実測補助価格と出典 |
| outputs/execution-review/notification-execution-results.csv | 全775通知の執行・費用・未決済一覧 |
| outputs/exit-search/candidate-trades.csv | 初回11案の個別計算 |
| outputs/exit-search/half-mix-trades.csv | 追加50/50案の個別計算 |
| outputs/exit-search/center-limit3-trades.csv | 追加中心指値3本案の個別計算 |
| outputs/exit-search/handoff-replay-input.private.json | 移植した再集計用の主比較507件。今回ローカル生成 |
| work/execution-review/、work/exit-search/、work/results-review/ | 元の取得・照合・分析スクリプト |

GitHub Actionsの一日保存artifactは期限切れになり得る。GitHubに保存したのは今回の集計・条件・検算・再集計コードであり、個別入力が自動でクラウドへ同期されたわけではない。新しい環境で原本を取得する場合も、既存データベース等へのアクセス権・接続設定は別途必要。レポートを読むだけなら不要。

入力JSONの匿名化したハッシュ・件数は[replay-input-manifest.json](replay-input-manifest.json)。データ取得時点が変わると配当・分割調整や欠損修正も変わり得るため、再取得しただけで原本との完全一致を保証しない。

## 方向別分析の追記

方向別の集計・分類条件・検算をsnapshots/direction-review/に保存。方向は通知時のch_slopeの符号、ほぼ横ばいは保存slope_atrが0.10以下。元と同じ507件。新たな個別入力の公開はない。

再実行にはローカルのfeatures-source/features.csv、candidate-trades.csv、half-mix-trades.csv、center-limit3-trades.csv、execution-review/benchmark-pairs.csv、results-review/notification-analysis-detail.csvを使用する。これらは上のoutputs/配下。引き継ぎ済みの[direction_analysis.py](replay/direction_analysis.py)がこれらを読み、個別明細を出力せず方向別集計を生成する。完全な実行例は[replay/README.md](replay/README.md)の追記を参照。
