# 送受を兼ねる機のファームウェア（csi-node）

**開発中（`v0.2.0`）。** 全機が 100 Hz で電波を出しながら、グループの他の機の電波を受けて CSI を出します。
設計は [ADR 0010](../../docs/decisions/0010-mesh-group-recording.md) の段階 1 です。
1 対 1 で使うなら、今までどおり [csi-tx](../csi-tx/README.md)・[csi-rx](../csi-rx/README.md) を使ってください。両者は混ぜて使えません。

## 使い方

```sh
uv run python scripts/make_dist.py --build        # .bin を作る
uv run csikit flash --group                       # つないだ全機に書き込み、グループに登録する
uv run csikit mesh status                         # 全機が電波で見えるか
uv run csikit channel 6                           # 全機のチャンネルを変える（全機が了解したときだけ）
uv run csikit mesh role tx --port /dev/ttyACM1    # その 1 台は送るだけにする（rx = 受けるだけ、both = 両方）
uv run csikit record --port /dev/ttyACM0 --duration 60 --label empty
uv run csikit unpair                              # 登録（鍵）を消す（人に渡す前に）
```

- 書き込むと、基板の元の中身・1 対 1 の組・Wi-Fi の設定は消えます
- 鍵の控えは `~/.config/csikit/groups/` に置かれます。人に渡さず、リポジトリにも入れないでください
- 仲間が 1 台も見えない機は、5 秒後からチャンネルを変えながら探します（ch11・前に揃った所・1〜13 を順に。最大 2 分ほど）。
  探す間も電波を出すので、使わない機は電源を切ってください
- 段階 1 では、1 台足す・外すときも全機を USB でつなぎ、`csikit flash --group --pair-only` で登録し直します

## 命令（921600 bps・応答は `#` 行）

| 命令 | 内容 |
|---|---|
| `WHO` | 役割・MAC・グループ・機番号・起動回数・版 |
| `MSTAT` | 他の機が見えているか（機ごとに `# mstat`、最後に `# ack cmd=MSTAT`） |
| `CH <1-13>` | 全機のチャンネルを変える。1 台でも了解しなければ変えない（`reason=no_ack missing=<機番号>`）。全機が揃うと NVS に残り、次の起動はそのチャンネルから始まる |
| `ROLE TX\|RX\|BOTH` | 電波を出すか・CSI を出力するか（NVS に残る） |
| `STEP AUTO\|1\|2\|4\|8` | 保存を省く段。連番がその倍数の行だけを出す（再起動で AUTO） |
| `TXP <2-20>` | この機の送信出力の上限 [dBm]（再起動で既定に戻る） |
| `GROUPSET …`・`GROUPCLEAR` | グループの登録・削除（再起動する。`GROUPSET` は `csikit` が送る） |
| `REBOOT`・`WDTTEST` | 再起動・ウォッチドッグの試験 |

試験用のビルド（`pio run -e m5stack-basic-test`。配らない）には、`RATE <10-1000>`（送る回数）、`REPLAY`（直前の制御を流し直す）、
`FORGE`（署名の違う命令を送る）が入ります。

## 出力

CSI の行は [csi-rx](../csi-rx/README.md) の `format=3` と同じです。`<tx>` で送った機を見分けます。1 秒ごとに次の行も出します。

| 行 | 主な欄 |
|---|---|
| `# stats` | `matched`（受けた CSI）・`written`（出した行）・`skipped`（段で省いた）・`dropped`（取りこぼし）・`step`、制御の `ctrl_ok`・`ctrl_bad`（署名違い）・`ctrl_replay`（流し直し）・`ctrl_unknown`（登録の無い機）・`ctrl_csi`（制御の CSI。行にしない） |
| `# send` | 自分が送った連番 `seq`・起動回数 `boot`・送信の失敗 |
| `# peer` | 送った機ごとの `rate_hz`・`missing`（欠けた連番）・`boot`・`rssi_dbm` |

`matched` = `written` + `skipped` + `dropped`（書き出し待ちの分だけずれる）。

## 安全のしくみ

- 制御はグループの鍵で署名する。CSI 用の電波には署名が無い（中身は計測の番号だけで、命令には使わない）
- 「起動回数＋通し番号」が、送り元ごとに覚えている値以下の制御は捨てる。起動回数は NVS に残す
- 起動回数を NVS に書けない機・未登録の機は、電波を出さず、無線の命令も受け付けない
- **残っている弱点:** 通し番号は NVS に残さない。受ける側が再起動してから、送り元の次の合図を聞くまで（通常 1 秒以内）は、
  送り元の今の起動の中で録音した命令が 1 回通りうる

## まだ無いもの

SD への記録・日時・開始/停止/印の共有（段階 2）、送る順番・時計合わせ・一覧の電波での配布（段階 3）。

## 動作確認の状況

M5Stack Basic 2 台と Gray 1 台で確認（2026-12-29・Linux。[記録](../../docs/test-log/2026-12-29-stage1-csi-node.md)）。
**未確認:** 4 台以上、1 時間以上の連続、USB につながない機、Windows・Mac。
