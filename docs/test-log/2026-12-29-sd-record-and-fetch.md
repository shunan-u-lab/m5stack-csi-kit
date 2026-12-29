# 2026-12-29 点検・受信・SD への記録と取り込み（doctor・record・sd_fetch・Linux 実機）

## 条件

- 機材: M5Stack Basic 2 台（CH9102。T1（送信機）・R1（受信機））。2 台とも USB で PC につないだ。R1 に SDHC カード（空き 7,412 MB）
- ファーム: 送信機・受信機とも `fw=1103-48c5499`（`csikit doctor` の表示）
- PC: ARM の Chromebook の Linux 開発環境（aarch64）、Python 3.14
- チャンネル 11。2 台の距離・置き方は記録していない。MAC はここに書かない（公開するリポのため）
- 書き込みはしていない

## 結果

`csikit doctor` は送信機・受信機・組が OK。NG の 2 件は `out/firmware/` に `.bin` が無いことだけ（書き込まないなら動作に影響しない）。

| 項目 | 設計値 | 実測値 | 差 | 測り方 |
|---|---|---|---|---|
| 受信レート（USB・30 秒） | 100 Hz | 99.6 Hz | −0.4 Hz | `# summary` の `rate_hz`（3,005 件） |
| 連番の欠け（USB・30 秒） | 0 | 12 | +12（約 0.4%） | `# summary` の `missing_seq` |
| 壊れた行（USB・30 秒） | 0 | 0 | なし | `# summary` の `bad_crc` |
| SD の記録中に捨てた行（約 22 秒） | 0 | 0 | なし | `# sd stop` の `dropped_lines` |
| SD の書き込みの失敗 | 0 | 0 | なし | `# sd info` の `errors` |
| SD の書き込みの最大の待ち | 250 ms 以下 | 72 ms | — | `# sd stop` の `write_max_ms` |
| バッファの最大の使用量 | 48 KB 以下 | 3,652 バイト | — | `# sd stop` の `buffer_high` |
| SD から取り込んだファイル | 読める | 2,174 件（56 本）を読めた | なし | `sd_fetch.py get` → `io.load_rx` |

- SD の記録は `sd_fetch.py time` → `SDSTART` → `SDSTOP` をシリアルで送った。取り込みは 740,303 バイト・10 秒（77 KB/s）
- 確かめていないこと: SD の行とシリアルの行の完全な一致、ボタンでの操作、長い記録、電池だけでの動作、液晶の表示

## 見つけた不具合: 出来事が 1 件も無いと「応答がありません」と出る

`sd_fetch.py get` は成功したが、`出来事を読めませんでした: 応答がありません（5 秒）` と出た。

- 受信機は答えている。出来事が無いときの応答は `# sdevents count=0` で、`total=` が付かない（`firmware/csi-rx/src/sd_log.cpp`）
- PC 側は `total=` のある形だけを待つ（`scripts/sd_fetch.py` の `EVENTS_HEAD`）
- データの取り込みには影響しない（5 秒待たされる）

## 次にどうするか

- 上の不具合を直す（`docs/tasks/backlog.md`）
- README の「動作確認の状況」の SD の行（キットのファームでは未確認）を、この結果に合わせて直す
