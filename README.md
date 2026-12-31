[English](README.en.md) | 日本語

# M5Stack CSI Kit

[![Code: MIT](https://img.shields.io/badge/code-MIT-blue.svg)](LICENSE-CODE)
[![Docs: CC BY 4.0](https://img.shields.io/badge/docs-CC_BY_4.0-lightgrey.svg)](LICENSE-DOCS)

**M5Stack Basic 2 台と PC で、Wi-Fi の CSI（Channel State Information）を記録するキット**です。
Wi-Fi CSI を研究する学生が、M5Stack Basic 2 台・PC・USB ケーブル 2 本を用意すれば、ルーターやほかの機器なしで
「書き込み → モニタで確認 → 記録」まで迷わず進めることを目指しています。PC 側の道具は、ほぼすべて `uv` で入ります。

- 送信機（T1）が 100 Hz で電波を送り、受信機（R1）がその CSI を PC に流します（USB・921600 bps）。PC なしで受信機の SD カードに記録することもできます
- ルーターは要りません。2 台は決まったチャンネル（既定は ch11）で直接やりとりします
- 記録には、条件（配置・人数・区間）を書くメタデータの下書きが自動で付きます

> **マイコン・CSI・プログラミングが初めての人へ:** スマホのたとえから始める [チュートリアル](docs/tutorial/README.md) を先に読んでください。

> **おことわり:** 周南公立大学 大学院 情報科学研究科 第1期生（2026）吉田信文 が個人として公開している研究用の道具です。大学・研究室の公式なものではなく、専門家の確認も受けていません。**サポートは行いません。**
> 動作を確かめた構成は 1 つだけです（下の「動作確認の状況」）。[おことわり](DISCLAIMER.md)を先に読んでください。

## 用意するもの

| もの | 数 | メモ |
|---|---|---|
| M5Stack Basic | 2 | 送信機（T1）と受信機（R1）。**日本で使うなら技適マークのある個体**（下の「電波法」） |
| データ通信のできる USB ケーブル（USB-C） | 2 | 充電専用のケーブルでは PC から見えません |
| PC | 1 | Linux・Windows・Mac・Chromebook（Linux 開発環境）。Windows・Mac は実機で未確認 |
| microSD カード（FAT32） | 任意 | PC なしで記録するときだけ |

- **要らないもの:** Wi-Fi ルーター、ほかのマイコンの基板・アンテナ・配線、Arduino IDE などの開発環境（ファームを自分で変える人だけ PlatformIO が要ります）
- **`uv` の外で入れるもの:** Windows・Mac の USB ドライバ（要る場合だけ。下の 1.）

## 版の選び方

| 使い方 | 版 |
|---|---|
| **2 台**（送信機 1・受信機 1）で記録する | [`v0.1.2`](https://github.com/shunan-u-lab/m5stack-csi-kit/releases/tag/v0.1.2) |
| **3 台以上**で記録をそろえる | [`v0.2.0`](https://github.com/shunan-u-lab/m5stack-csi-kit/releases/tag/v0.2.0)。使い方は [チュートリアル 9 章](docs/tutorial/09_group_recording.md)、設計は [ADR 0010](docs/decisions/0010-mesh-group-recording.md) |

`main` は開発中の内容に変わっていきます。**使うときは、版を指定して取ってください**（下の 1. の命令）。
下の「はじめかた」は **2 台の手順**です。3 台以上なら、`git clone` の `v0.1.2` を `v0.2.0` に替えて 1. を済ませ、続きはチュートリアル 9 章へ進んでください。

`v0.2.0` の台数の目安: **実機で確かめたのは 3 台まで**です。設計上の上限は 16 台で、全機が送って受けるなら 5〜9 台までを勧めます（計算上の目安。4 台以上は未確認）。

- ファームと PC 側の道具は、同じ版に揃えてください。手順書も、その版に入っているものを読んでください
- 後の版で直した不具合は、`v0.1.2` には入りません
- `v0.2.0` にも 2 台用のファームが入っています。受信機の液晶の並びを `csi-node` に合わせ、SD の記録の止め際などの不具合を直した版です。書き込みから 1 分の記録・取り込みまでを実機で確認しました（2026-12-31・Linux・[記録](docs/test-log/2026-12-31-two-board-firmware-v0.2.0.md)）。長い記録は**未確認**なので、2 台で使うなら、今は `v0.1.2` を勧めます
- `v0.1.1` 以前のファームは、使っているライブラリの配布が止まり、新しい環境では自分でビルドできません（リリースの `.bin` は使えます）。
  `v0.1.2` はその取得先を直した版で、機能は `v0.1.1` と同じです

## はじめかた

### 1. 道具を入れる

[uv](https://docs.astral.sh/uv/) を入れてから:

```sh
git clone --branch v0.1.2 https://github.com/shunan-u-lab/m5stack-csi-kit.git
cd m5stack-csi-kit
uv sync                        # Python とライブラリ
uv tool install esptool        # 書き込みの道具
```

取るときに `detached HEAD` という英語の説明が出ますが、版を指定したときの正常な表示です。

Windows・Mac では USB ドライバが要ることがあります（M5Stack Basic の USB 変換チップは、新しい版が CH9102、古い版が CP2104）。
Linux では、シリアルポートを使える集団（Debian・Ubuntu は `dialout`）に入ってからログインし直してください。
Debian・Ubuntu では、モニタの窓を出す部品も入れてください: `sudo apt install python3-tk`（無いと `csikit monitor` の窓が開きません）。
**Chromebook** は、Linux 開発環境をオンにし、M5Stack を Linux 側に渡す手順が要ります（[チュートリアルの付録](docs/tutorial/chromebook.md)。ARM の Chromebook で確認）。
足りないものは次の `doctor` が教えます。

### 2. ファームウェアを用意する

[`v0.1.2` のリリース](https://github.com/shunan-u-lab/m5stack-csi-kit/releases/tag/v0.1.2) から `csi-tx-m5stack-basic.bin` と
`csi-rx-m5stack-basic.bin` を取り、`out/firmware/` に置きます（`SHA256SUMS` で確かめられます）。

自分でビルドする場合（ファームを変えたい人向け）:

```sh
uv tool install platformio
uv run python scripts/make_dist.py --build    # out/firmware/ に .bin を作る
```

### 3. 点検する

```sh
uv run csikit doctor
```

道具・ファーム・USB のポート・M5Stack Basic の応答・組の状態を順に見て、問題があれば直し方を表示します。

### 4. 書き込んで組ませる

まだこのキットのファームが入っていない M5Stack Basic は、どちらが送信機か分かりません。**1 台ずつ** USB につないで
`uv run csikit doctor` を実行し、ポート名（Linux は `/dev/ttyACM0`、Windows は `COM3` など）を控えてから:

```sh
uv run csikit flash --tx-port <T1 にするポート> --rx-port <R1 にするポート>
```

- **書き込むと、M5Stack Basic の元の中身（買ったときのデモなど）は消えます。** 残したい場合は先に `scripts/backup_flash.py` で吸い出してください
- **書き込み直すと、M5Stack Basic に保存した設定も消えます**（ファームの更新のときも同じ）。組は `flash` が入れ直しますが、
  受信機の時刻の取得に使う Wi-Fi（名前・パスワード）と画面の明るさは消えたままです。時刻も記録したい人は、書き込みの後に設定し直してください:
  `uv run python scripts/sd_fetch.py --port <R1 のポート> wifi --ssid <Wi-Fi の名前>`（パスワードは入力を求められます。画面には出ません）
- 書き込みの後、2 台を組ませます（相手の MAC と、組ごとに新しく作った鍵を、それぞれの M5Stack Basic に置きます）。受信機は再起動に最大 40 秒ほどかかります
- 2 回目からはポートを指定しなくても、`WHO` という命令で送信機・受信機を見分けます。組ませ直すだけなら `uv run csikit flash --pair-only`

うまくいくと、液晶の状態の帯が送信機は緑の `SENDING`、受信機は緑の `RX from T1` になります。

### 5. モニタで確かめる

```sh
uv run csikit monitor
```

上に振幅のヒートマップ（直近 10 秒）、下に RSSI、題名に受信レート（約 100 Hz）・欠け・取りこぼしを表示します。
手を振ると模様が乱れるのが見えるはずです。受信機はリセットしません。多機能のビューアは `scripts/live_csi.py` です。

### 6. 記録する

```sh
uv run csikit record --duration 60 --label empty
```

受信機をリセットせずに `data/raw/<日時>-<ラベル>.csv` に記録し（SD に記録中のセッションも切りません）、`data/meta/<同じ名前>.toml` にメタデータの下書きを書きます。
下書きの `TODO`（配置・人数・区間など）は、記憶が新しいうちに埋めてください（書き方: [docs/decisions/0003](docs/decisions/0003-recording-metadata-format.md)、
記入例: [examples/meta/](examples/meta/)）。

PC なしで記録するときは、受信機に SD カードを入れて、ボタン A で開始・B で停止・C で印を付けます。
取り込みは `uv run python scripts/sd_fetch.py`（[受信機の README](firmware/csi-rx/README.md) の「SD カードへの保存」）。

### 7. チャンネル・出力を変える、組を消す

```sh
uv run csikit channel 12      # 2 台のチャンネルを変える（1〜13。再起動すると 11 に戻る）
uv run csikit txpower 8       # 送信機の出力を変える [dBm]（2〜20。段階に丸められる。再起動すると既定に戻る）
uv run csikit unpair          # つながっている M5Stack Basic の組（相手の MAC と鍵）と Wi-Fi の設定を消す（人に渡す前に。1 台だけなら --port）
```

チャンネルと出力は、受信機が署名つきの指示を送信機に無線で伝えます（送信機の USB は要りません）。
欠けが多いときはチャンネルを変えると減ることがあります（下の「動作確認の状況」のパケットロス）。記録の途中では変えないでください。

## 記録の形と読み込み

```python
from csikit import io

cap = io.load_rx("data/raw/20260101-120000-empty.csv")   # .csv.zst もそのまま読める
```

1 行の形式・列の意味は [受信機の README](firmware/csi-rx/README.md) の「出力」にあります。
長い記録は `uv run python scripts/raw_store.py compress` で約 1/5 に圧縮できます（[docs/decisions/0004](docs/decisions/0004-raw-storage-zstd-parquet.md)）。

## 倫理と安全

- **CSI は、壁越しでも人の在室や動きを映します。** 測られていることを知らない人を測らないでください。
  人を対象にする実験は、所属機関の研究倫理の手続き（倫理審査など）に従い、参加者の同意を得てください
- 記録は、在室や生活の様子を表す**個人に関する情報**になりえます。公開・共有する前に、何が読み取れるかを考えてください
- 周りの Wi-Fi のビーコンを調べる道具（`scripts/beacon_scan.py`）は、近所のアクセスポイントの名前（SSID）と識別子（BSSID）を表示します。
  画面や結果を共有するときは `--mask` で伏せてください
- 送信機は電波を送り続けます。記録しないときは電源を切ってください（周りの Wi-Fi への影響は測っていません）
- 医療・防犯・見守りなど、人の安全に関わる用途には使わないでください

### 電波法（日本で使う場合）

- **技適マーク（工事設計認証）のある M5Stack Basic を、改造せず**（アンテナの付け替えなど）に使ってください。
  認証の無い個体・海外向けの個体を日本で使うと、電波法に触れるおそれがあります
- ファームウェアは国の設定を日本（`JP`・ch1〜13）にしています。日本の外で使う場合は、その国の規則を自分で確かめてください

### 制御の署名

受信機から送信機への命令（チャンネル・出力の切り替え）には、組ごとの鍵で署名しています（[docs/decisions/0005](docs/decisions/0005-control-auth-and-tx-power.md)）。
鍵は M5Stack Basic の中（NVS・暗号化なし）にあるので、M5Stack Basic を人に渡す・返す前は組を消してください（2 台ともつないで `uv run csikit unpair`）。
守れるもの・守れないもの（電波から測られることは防げない）と自分でできることは、[チュートリアル 8 章](docs/tutorial/08_security.md) にたとえつきで書いています。

## 動作確認の状況

| 項目 | 状況 |
|---|---|
| ファームウェア（元の研究で M5Stack Basic 2 台・Linux） | 約 100 Hz・受信機内の取りこぼし 0 を確認 |
| `csikit doctor` | Linux の実機で、送信機・受信機の見分け、古いファーム・組の未設定の判定、組が揃えば「問題はありません」を確認（2026-10-28） |
| `csikit channel / txpower / unpair` | Linux の実機 2 台で、ch6 → ch11、出力 8 dBm 指定（実際 6.25 dBm）、2 台の組の消去 → `doctor` が未設定を案内 → `flash --pair-only` で元どおりを確認（2026-10-28） |
| 組を NVS に置く形（`PAIRSET`）・`csikit flash` | Linux の実機 2 台で、書き込み・組ませ・組み直し（`--pair-only`）・`PAIRCLEAR`、署名つきのチャンネル切替（鍵が違えば拒む）を確認（2026-10-28） |
| Chromebook（ARM・Linux 開発環境の Debian 13） | 上の `doctor`・`flash`・`monitor`・`record` は、すべてこの環境で確認（2026-10-28）。買ったままの別の ARM の Chromebook でも、付録の手順から一式が動いた（2026-10-28）。Intel・AMD の Chromebook は未確認 |
| Windows | 実機は**未確認**（CI のテストとファームのビルドは通過） |
| Mac | 実機は**未確認**（CI のテストとファームのビルドは通過） |
| パケットロス（無線の区間） | PC の両脇に 2 台を置き、各チャンネル 1 分（2026-10-28）: 全体 1.06 %、既定の ch11 は 0.32 %、チャンネルにより 0.08〜2.81 %。受信機の中の取りこぼしは 0。周りの Wi-Fi の混み具合で変わる（[記録](docs/test-log/2026-10-28-packet-loss-60s-per-channel.md)）。ch11 で送信出力を 19.5 → 0.75 dBm に下げてもロス率は 0.38〜1.11 % で増えなかった（[記録](docs/test-log/2026-10-28-tx-power-vs-loss-ch11.md)） |
| SD カードへの記録（受信機） | 元の研究のファームで、SD の CSI 行がシリアルの行と行数・中身・順番とも一致することを確認（[ADR 0006](docs/decisions/0006-sd-card-logging.md)）。このキットのファームでも、約 1 分の記録で 6,299 行の完全な一致と、USB での取り込みを確認（2026-12-29・受信機は M5Stack Gray。[記録](docs/test-log/2026-12-29-m5stack-gray-as-receiver.md)）。長い記録は**未確認** |
| M5Stack Gray（販売終了） | 1 台を受信機にし、Basic 用の `.bin` のまま約 100 Hz・受信機内の取りこぼし 0 を確認（2026-12-29・[記録](docs/test-log/2026-12-29-m5stack-gray-as-receiver.md)）。送信機としては**未確認** |
| `csikit monitor / record` | Linux の実機で、受信機をリセットせずに約 100 Hz で表示・記録できることを確認（2026-10-28。このキットのファームで 20 秒の記録の連番の欠けは 3） |
| 3 台以上のグループ（`v0.2.0`・`csi-node`） | M5Stack Basic 2 台・Gray 1 台で、100 分の記録の SD の取りこぼし 0・説明のつかない差 0 を確認。5 台・9 台のときに 1 台が受けて書く量も、3 台でまねて 30 分ずつ取りこぼし 0（2026-12-31・Linux・[記録](docs/test-log/2026-12-31-stage5-long-run.md)）。**4 台以上の実機・Windows・Mac は未確認** |
| CI（Linux・Windows・Mac） | テストとファームのビルドが通ることを確認（Mac は Apple Silicon の runner）。リリースのタグで 3 OS が自動で動く。それ以外は手動で動かす（Linux だけか 3 OS かを選ぶ） |

## リポジトリの中身

```
firmware/csi-tx/     送信機のファームウェア（命令の一覧は README）
firmware/csi-rx/     受信機のファームウェア（出力の形式・SD の使い方は README）
firmware/csi-node/   送受を兼ねる機のファームウェア（3 台以上のグループ用）
firmware/shared/     送受で共有する部品（署名・組・液晶・見張り）
src/csikit/          PC 側（csikit の命令・記録の読み込み・メタデータ）
scripts/             記録・取り込み・圧縮などの道具
examples/meta/       メタデータの雛形と記入例
docs/decisions/      設計の判断とその理由（ADR）
```

## 引用のしかた

論文・発表でこのキットを使ったときは、次を書くと、読み手が同じ計測の環境を手に入れられます。

- **版を固定する。** `main` は変わり続けるので、使ったリリースのタグ（例: `v0.1.2`）かコミットのハッシュを書く。
  リポのページの「Cite this repository」（[CITATION.cff](CITATION.cff) から作られる）で、BibTeX・APA の形を写せる
- **基板に入っていたファームの版を書く。** `uv run csikit doctor` の `fw=`（送信機・受信機の両方）。PC 側の版と同じとは限らない。
  `csikit record` が作るメタデータの下書きの `firmware_rev` にも入る（送信機の版は、送信機を PC につないで記録したときだけ）
- **キットが決めている計測の条件を書く**（変えたなら、変えた値）:
  - 送信: 送信機 1 台から 10 ms ごと（約 100 パケット/秒）、802.11n MCS0・20 MHz 幅（HT20）
  - CSI: HT-LTF の 56 本（番号 −28〜+28 から 0 番を除く）、アンテナ 1 本
  - チャンネルと送信出力（`csikit channel`・`txpower` で変えたなら、その値。出力の既定は ESP32 の既定の 19.5 dBm）
  - 受信機は、組んだ送信機の CSI だけを出す（ほかの送信元は数えるだけ）

### `fw=` の読み方とたどり方

`fw=` は「ビルドした日の月日-ビルドしたときの git の `HEAD` の短いハッシュ」です（例: `1028-3b8f078`。作り方は `firmware/shared/fw_version.py`）。
ソースの中身からではなく日付とコミットから作るので、同じソースでも別の日・別のコミットでビルドすれば別の文字列になります。

| 形 | 意味 | たどれるか |
|---|---|---|
| `1028-3b8f078` | コミット済みのソースからビルドした | このリポにあるコミット（`main`・タグ）なら、たどれる |
| `1028-3b8f078+` | `firmware/` にコミットしていない変更がある状態でビルドした | **たどれない**（変えた中身はどこにも残らない） |
| `1028-nogit` | git の無い場所（ZIP を展開したフォルダなど）でビルドした | **たどれない** |

たどり方（このリポをクローンして）:

```sh
git log -1 3b8f078                          # どのコミットか・日付
git diff v0.1.0 3b8f078 -- firmware/        # リリースとファームの中身が同じか（何も出なければ同じ）
git show 3b8f078:firmware/csi-rx/src/main.cpp  # その時点のソース（git checkout 3b8f078 でビルドし直せる）
```

- 計測には `+` も `nogit` も付いていない版を使う。ファームを書き換えたら、コミットしてからビルドし直す（他人がたどれるようにするなら push する）
- 自分の手元にしか無いコミットや、マージの後に消えた PR のブランチのコミットは、ほかの人はたどれない。`main` かタグからビルドする
- `fw=` に入っていないもの: ビルドの設定（`-D` で変える起動時の送信出力 `CSI_TX_POWER_QDBM`・SD を使うか `CSI_SD` など）。
  `platformio.ini` を書き換えれば `+` が付くが、外から渡すと付かない。変えたなら、論文にその値を書く

チュートリアルの図・文章を論文・スライドに転載するときは、CC BY 4.0 のクレジットの表示が要ります（[LICENSE-DOCS](LICENSE-DOCS)）。
プログラムを使っただけなら、引用はライセンスの義務ではありませんが、再現のために書くことを勧めます。

## ライセンス

- プログラム（`src/`・`tests/`・`scripts/`・`firmware/`・`examples/`）: **MIT** — [LICENSE-CODE](LICENSE-CODE)
- 文書（Markdown）: **CC BY 4.0** — [LICENSE-DOCS](LICENSE-DOCS)
- 概要: [LICENSE](LICENSE)
