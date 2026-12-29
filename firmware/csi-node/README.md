# 送受を兼ねる機のファームウェア（csi-node）

**開発中（`v0.2.0`）。** 全機が 100 Hz で電波を出しながら、グループの他の機の電波を受けて CSI を出します。
どの 1 台で操作しても、全機の SD の記録が同時に始まり・止まり・印が付きます。
設計は [ADR 0010](../../docs/decisions/0010-mesh-group-recording.md) の段階 3-2（全機共通の時計と一巡の番号 `round`）までです。
1 対 1 で使うなら、今までどおり [csi-tx](../csi-tx/README.md)・[csi-rx](../csi-rx/README.md) を使ってください。両者は混ぜて使えません。

## 使い方

```sh
uv run python scripts/make_dist.py --build        # .bin を作る
uv run csikit flash --group                       # つないだ全機に書き込み、グループに登録する
uv run csikit mesh status                         # 全機が電波で見えるか
uv run csikit channel 6                           # 全機のチャンネルを変える（全機が了解したときだけ）
uv run csikit mesh role tx --port /dev/ttyACM1    # その 1 台は送るだけにする（rx = 受けるだけ、both = 両方）
uv run csikit mesh start                          # 全機の SD の記録を始める（PC の日時も教える）
uv run csikit mesh mark door                      # 全機の記録に印を付ける
uv run csikit mesh stop                           # 全機の SD の記録を止める
uv run csikit record --port /dev/ttyACM0 --duration 60 --label empty   # USB に記録し、全機の SD も始めて止める（--no-sd で USB だけ）
uv run python scripts/sd_fetch.py --port /dev/ttyACM0 --label empty get --all   # 1 台ずつ SD から取り込む
uv run csikit mesh check data/raw/<記録>.csv …    # 無い行の理由を数える
uv run csikit merge                               # まとめられる記録（sid）の一覧
uv run csikit merge <sid>                         # 全機のファイルを、時計を合わせて 1 つの表にまとめ、照合する
uv run csikit unpair                              # 登録（鍵）を消す（人に渡す前に）
```

- 書き込むと、基板の元の中身・1 対 1 の組・Wi-Fi の設定は消えます
- 鍵の控えは `~/.config/csikit/groups/` に置かれます。人に渡さず、リポジトリにも入れないでください
- 仲間が 1 台も見えない機は、5 秒後からチャンネルを変えながら探します（ch11・前に揃った所・1〜13 を順に。最大 2 分ほど）。
  探す間も電波を出すので、使わない機は電源を切ってください
- 今は、1 台足す・外すときも全機を USB でつなぎ、`csikit flash --group --pair-only` で登録し直します

## 記録

| 操作 | ボタン | 命令 |
|---|---|---|
| 開始（全機） | A | `csikit mesh start` |
| 停止（全機） | B | `csikit mesh stop` |
| 印（全機） | C（短く） | `csikit mesh mark <名前>` |

- 押した機が音を鳴らします。開始は高く短い音、印は中くらいの短い音、停止は少し低い音。**低く長い音は、効かなかった**（記録中に開始を押した・記録していないのに停止や印を押した など）
- 開始は約 1 秒後に全機で揃えて始まります。同じ記録のファイルには、同じ番号（`sid`）が入ります
- 液晶は `STARTING` → `REC 3/3` と変わります。足りないときは `REC 2/3 no 2`（2 番が書いていない）。印を付けると `MARK 1 OK`
- 停止すると CSI の記録はすぐ止まりますが、約 3 秒はファイルを閉じません（全機の返事を書くため）。その間は `SAVING` と出ます。
  **電源を切るのは、切る機の液晶が `3/3 OK` に変わってから**
- 圏外へ出た機は記録を続け、戻ると合流します。圏外の間に停止されていれば、戻ったときに止まります
- 記録中に再起動した機は、2〜3 秒で同じ `sid` の新しいファイルに続けます。仲間が見えなければ 1 台で再開し、`REC ALONE` と出ます
- 日時は 1 台が知れば全機に伝わります（PC の `mesh start`・`record`、または 1 台だけに `sd_fetch.py wifi` で NTP の Wi-Fi を設定）
- 記録中は、チャンネル・出力・役割を変えられません

SD のファイルは詰めた形式（`S0001.csb`。CSV の約 45 %）で、`sd_fetch.py` が今までと同じ CSV に戻します。SD に CSV のまま書くなら `SDFMT CSV`。

`mesh check` は、送った機ごとに連番を次のように分けます。「説明のつかない差」が 0 なら、無い行の理由がすべて分かっています。

| 表示 | 意味 |
|---|---|
| 行 | CSI の行がある |
| 受けた印が無い | 電波で届かなかった（送っていない場合も含む。`merge` は区別する） |
| 省いた | 受けたが、保存を省く段の決まりで書いていない |
| 失った | 受けて残す番なのに行が無い（基板の中・SD・USB で失った） |
| 記録が途切れた間 | SD の失敗からの立て直し・再起動の間 |

### 共通の時計と一巡の番号（`round`）

全機が 1 つの時計を共有し、10 ms の一巡ごとに、機ごとに決まった時刻に 1 発ずつ送ります。同じ `round` の行は、同じ一巡に測った全経路です。

- 時計は、先に動いていた機のものに揃います。基準の機が止まっても、残った機が同じ時計を引き継ぎます
- 記録中の時計のずれは約 0.1 ms です。解析では `csikit merge` が後からさらに細かく合わせます
- 保存を省くとき（`STEP`）は `round` で決めるので、残した一巡には全経路の行が残ります（電波が届かなかった分を除く）

### 全機の記録を 1 つにまとめる（`csikit merge`）

`sd_fetch.py` で全機の SD を取り込んでから使います（USB だけに記録した機は、その記録を使います）。
`data/processed/<sid>.merged.parquet` に全機の行を時刻の順に書き、同じ名前の `.txt` に報告を残します。元の記録は変えません。

- **時計:** 同じ 1 発の電波を受けた 2 機の受信時刻を比べて合わせます。**3 台以上が要ります。** 2 台だけの記録は、開始の合図で大まかに（数十 ms ずれうる）合わせます
- **照合:** 送った機 → 受けた機ごとに、送る番が来た連番すべてを、行がある・届かない・送っていない・省いた・失った・記録が途切れていた に分けます。
  「説明のつかない差」が 0 なら、無い行の理由がすべて分かっています（0 でなければ終了コード 1）
- **ファイルの無い機:** 他の機の控えから、何行書いていたかを出します（CSI は戻りません）
- 停止が遅れて届いた機の余分な行は、表に入れません

```python
from csikit import merge
cap = merge.load_path("data/processed/<sid>.merged.parquet", tx=1, rx=2)   # N1 が送り N2 が受けた分
cap.time_sec   # 記録の始まりからの時刻。どの経路でも同じ時計
```

## 命令（921600 bps・応答は `#` 行）

| 命令 | 内容 |
|---|---|
| `WHO` | 役割・MAC・グループ・機番号・起動回数・版 |
| `MSTAT` | 他の機が見えているか（機ごとに `# mstat`、最後に `# ack cmd=MSTAT`。記録中か・`sid`・SD の状態・日時も） |
| `MSTART`・`MSTOP` | 全機の SD の記録を始める・止める。応答の `recording=`・`no_card=`・`error=`・`missing=` は機番号 |
| `MMARK [ラベル]`・`MCANCEL <印の番号>` | 全機の記録に印を付ける・印の取り消しを足す（元の印の行は消えない） |
| `TIME <日時> <UTC からの差 秒>` | 日時を教える（日時は UNIX 秒かミリ秒） |
| `WIFISET …`・`WIFICLEAR` | 起動時に NTP を使う Wi-Fi（`sd_fetch.py wifi` が送る） |
| `SDLS`・`SDGET`・`SDRM`・`SDINFO`・`SDROTATE`・`SDEVENTS` | この機の SD（csi-rx と同じ。`sd_fetch.py` が使う） |
| `SDFMT PACK\|CSV` | SD に書く形（NVS に残る。次のファイルから） |
| `HEAD` | 起動時の見出し（機の一覧）をもう一度出す |
| `CH <1-13>` | 全機のチャンネルを変える。1 台でも了解しなければ変えない（`reason=no_ack missing=<機番号>`）。全機が揃うと NVS に残り、次の起動はそのチャンネルから始まる |
| `ROLE TX\|RX\|BOTH` | 電波を出すか・CSI を出力するか（NVS に残る） |
| `STEP AUTO\|1\|2\|4\|8` | 保存を省く段。`round` がその倍数の行だけを出す（送った機の時計が違う間は連番で決める。再起動で AUTO） |
| `SLOT ON\|OFF` | 一巡の決まった時刻に送るか（再起動で ON）。OFF は自分の 10 ms ごとに送る。比べるための命令で、全機に 1 台ずつ送る |
| `TXP <2-20>` | この機の送信出力の上限 [dBm]（再起動で既定に戻る） |
| `GROUPSET …`・`GROUPCLEAR` | グループの登録・削除（再起動する。`GROUPSET` は `csikit` が送る） |
| `REBOOT`・`WDTTEST` | 再起動・ウォッチドッグの試験 |

試験用のビルド（`pio run -e m5stack-basic-test`。配らない）には、`RATE <10-1000>`（送る回数）、`REPLAY`（直前の制御を流し直す）、
`FORGE`（署名の違う命令を送る）、`MUTE <秒>`（圏外のまね）、`LATE <ms>`（送る処理の遅れのまね）、`REPLAYSTOP <秒>`（録音した停止を流す）、`SDFAULT <回数>`（SD の失敗のまね）が入ります。

## 出力

CSI の行は [csi-rx](../csi-rx/README.md) の `format=3` に、`<seq>` の次の 2 列 `<tx_boot>`（送った機の起動回数）・`<round>`（一巡の番号。分からないときは -1）を足した `format=4` です。`<tx>` で送った機を見分けます。1 秒ごとに次の行も出します。

| 行 | 主な欄 |
|---|---|
| `# stats` | `matched`（受けた CSI）・`written`（出した行）・`skipped`（段で省いた）・`dropped`（取りこぼし）・`step`、制御の `ctrl_ok`・`ctrl_bad`（署名違い）・`ctrl_replay`（流し直し）・`ctrl_unknown`（登録の無い機）・`ctrl_csi`（制御の CSI。行にしない） |
| `# send` | 自分が送った連番 `seq`・起動回数 `boot`・送信の失敗 |
| `# peer` | 送った機ごとの `rate_hz`・`missing`（欠けた連番）・`boot`・`rssi_dbm` |
| `# rxlist` | 受信の一覧。`node` の `boot` の、連番 `base` から 128 発を受けたか（1 発 1 ビット。小さい番号が各バイトの下の桁） |
| `# txlist` | 送信の一覧。自分の連番 `base` から 128 発を送れたか（形は `# rxlist` と同じ） |
| `# ledger` | 帳簿。`node` が送った連番・書いた行・失った行・機ごとの受けた数の累計。`via=self` は自分の分（1 秒ごと）、`via=air` は合図で聞いた他の機の控え（5 秒ごと）。記録中だけ |
| `# sync` | 共通の時計 `mesh_us` と受信時刻 `rx_us` の対応。`hop`（基準の機から何台目か。基準は 0）・`src`（合わせている相手）・`locked`（電波で合わせ終えたか）・`adj_us`（直前の補正） |
| `# clock` | 受信時刻 `rx_us` と日時 `unix_ms` の対応（日時を知っているとき） |
| `# sdstat`・`# sdrows` | SD に書いた量・行・失った行（記録中） |

出来事があったときの行: `# mesh clock`（時計を始めた・合わせた・引き継いだ）・`# mesh session`（どの記録の一部か）・`# ticket`（開始・停止・再開）・`# mark`・`# cancel`・`# receipt`（どの機に届いたか）・`# step`（省く段を下げた）。

`matched` = `written` + `skipped` + `dropped`（書き出し待ちの分だけずれる）。

## 安全のしくみ

- 制御はグループの鍵で署名する。CSI 用の電波には署名が無い（中身は計測の番号だけで、命令には使わない）
- 「起動回数＋通し番号」が、送り元ごとに覚えている値以下の制御は捨てる。起動回数は NVS に残す
- 起動回数を NVS に書けない機・未登録の機は、電波を出さず、無線の命令も受け付けない
- 記録の状態（番号 `epoch`・`sid`・記録中か）も NVS に残し、大きい番号だけを採る。録音した「停止」は番号が古いので、再起動の直後でも効かない
- **残っている弱点:** 通し番号は NVS に残さない。受ける側が再起動してから、送り元の次の合図を聞くまで（通常 1 秒以内）は、
  送り元の今の起動の中で録音した命令が 1 回通りうる（チャンネルの変更と、日時。日時は、教えられた機の次の合図で直る）

## まだ無いもの

送る順番を既定にするかの最終判断（段階 3-3。仕組みは入っている）・一覧の電波での配布（段階 3-4）。

## 動作確認の状況

M5Stack Basic 2 台と Gray 1 台で確認（2026-12-29・Linux。[段階 1](../../docs/test-log/2026-12-29-stage1-csi-node.md)・[段階 2](../../docs/test-log/2026-12-29-stage2-group-recording.md)・[段階 3-1](../../docs/test-log/2026-12-29-stage3-ledger-merge.md)・[段階 3-2](../../docs/test-log/2026-12-29-stage3-2-clock-round.md)）。
**未確認:** `STARTING`・`SAVING` の見え方、電源を切る・カードを抜く・部屋の外へ持ち出す、NTP、
4 台以上、1 時間以上の連続、USB につながない機、Windows・Mac。
