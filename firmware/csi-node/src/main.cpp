// CSI の送受を兼ねる機（csi-node・docs/decisions/0010 の段階 1）。
//
// 全機が同じファームで、100 Hz の CSI 用の電波を出しながら、グループの他の機の電波を受けて CSI をシリアルに
// 1 行ずつ出す。ルーター・親機は使わない（ESP-NOW のブロードキャスト・固定チャンネル・固定レート）。
//
// - グループ: 番号・機番号・MAC の一覧・鍵を NVS に置く（GROUPSET。firmware/shared/CsiGroup）。
//   未登録・NVS の異常では電波を出さず、無線の命令も受け付けない
// - CSI の行の形は受信機（firmware/csi-rx）の format=3 と同じ。<tx> で送った機を見分ける
// - CSI コールバックは Wi-Fi タスクで走るので、キューに積んで別のタスクで書き出す。あふれたら数える（dropped）
// - 保存の省き方（STEP）: 送る側は 100 Hz のまま、受ける側が連番で決めて 1・1/2・1/4・1/8 を残す。
//   文字にする前に省く（重いのは書き出し）。省いた数は skipped に数える
// - 制御パケット（1 秒ごとの合図・チャンネルの変更）は、グループの鍵で署名する（firmware/shared/CsiAuth）。
//   流し直しは「送り元の起動回数＋通し番号」が覚えている値以下なら捨てる（ctrl_replay）
// - チャンネルの変更は、全機が了解したときだけ行う（1 台でも欠けたら変えない）
//
// シリアルの命令（921600 bps。応答は # 行）:
//   WHO                役割・MAC・グループ・機番号・起動回数・版
//   MSTAT              他の機が見えているか（機ごとに # mstat の行、最後に # ack cmd=MSTAT）
//   CH <1-13>          全機のチャンネルを変える（全機が揃えば NVS に残る）
//   ROLE TX|RX|BOTH    CSI 用の電波を出すか・CSI を出力するか（NVS に残る）
//   STEP AUTO|1|2|4|8  保存を省く段（再起動で AUTO）
//   TXP <2-20>         この機の送信出力の上限 [dBm]（再起動で既定に戻る）
//   GROUPSET … / GROUPCLEAR   グループの登録・削除（再起動する）
//   REBOOT / WDTTEST   再起動 / ウォッチドッグの試験
//   試験用のビルドだけ（CSI_NODE_TEST=1）: RATE <Hz>・REPLAY・FORGE
//
// 段階 1 にまだ無いもの: SD への記録・日時・開始/停止/印の共有（段階 2）、送る順番・時計合わせ（段階 3）。

#include <Arduino.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <freertos/queue.h>
#include <stddef.h>
#include <string.h>

#include <CsiAuth.h>
#include <CsiBoot.h>
#include <CsiButtons.h>
#include <CsiGroup.h>
#include <CsiLcd.h>

#ifndef CSI_FW_VERSION
#define CSI_FW_VERSION "unknown"
#endif
#ifndef CSI_NODE_TEST
#define CSI_NODE_TEST 0
#endif

using csi_group::MAX_NODES;

// ---- 設定（全機で揃える） ---------------------------------------------------

constexpr uint8_t HOME_CHANNEL = 11;  // 最初のチャンネル（全機が揃ったことがあれば、起動時はその所）
constexpr uint8_t CHANNEL_MIN = 1;    // 日本で OFDM が使える範囲
constexpr uint8_t CHANNEL_MAX = 13;
constexpr const char *COUNTRY_CODE = "JP";
constexpr uint32_t SEND_RATE_HZ = 100;  // CSI 用の電波の回数 [Hz]
constexpr uint32_t US_PER_SEC = 1000000;
constexpr uint32_t US_PER_TICK = 1000;  // 1 tick = 1 ms（CONFIG_FREERTOS_HZ=1000）
constexpr wifi_phy_rate_t PHY_RATE = WIFI_PHY_RATE_MCS0_LGI;  // 802.11n。HT-LTF まで CSI が取れる
constexpr uint32_t SERIAL_BAUD = 921600;       // [bit/s]
constexpr size_t SERIAL_TX_BUFFER = 8192;      // [byte]
constexpr size_t SERIAL_RX_BUFFER = 1024;      // [byte]（GROUPSET の 1 行が入る長さ）
constexpr size_t COMMAND_MAX_LEN = 400;        // 命令 1 行の最大 [byte]（GROUPSET は 16 台で約 330）
constexpr uint32_t USB_ROWS_MAX = 250;         // USB で取りこぼさない行数 [行/秒]（段階 0 の実測）
constexpr uint32_t LOOP_DELAY_MS = 10;
constexpr uint32_t REPORT_INTERVAL_MS = 1000;
constexpr uint32_t HELLO_INTERVAL_MS = 1000;   // 署名つきの合図の間隔 [ms]
constexpr uint32_t PEER_LOST_MS = 3000;        // 合図がこれだけ途絶えたら「見失った」[ms]
constexpr uint32_t WATCHDOG_MS = 5000;      // 全機の合図がこれだけ途絶えたら、チャンネルを変えて探す [ms]
constexpr uint32_t SEARCH_MIN_MS = 2500;    // 探すとき 1 つのチャンネルで待つ時間 [ms]（合図は 1 秒ごと）
constexpr uint32_t SEARCH_JITTER_MS = 1500;  // それに足す乱数の幅 [ms]
constexpr uint32_t HALT_REPEAT_MS = 2000;
constexpr uint32_t WDT_TEST_BLOCK_MS = 10000;  // ウォッチドッグの 5 秒より長く
constexpr uint32_t STARTUP_DELAY_MS = 1000;
// 書き出しが追いつかない秒がこれだけ続いたら、段を 1 つ下げる（AUTO のときだけ。戻さない）
constexpr uint32_t STEP_DOWN_AFTER = 2;

// チャンネルの変更
constexpr uint32_t CH_ATTEMPTS = 5;           // 予告を送る回数の上限（ブロードキャストは再送されない）
constexpr uint32_t CH_ACK_WAIT_MS = 150;      // 1 回ごとに了解を待つ時間 [ms]
constexpr uint32_t CH_REPEAT = 5;             // 実行・取りやめを送る回数
constexpr uint32_t CH_REPEAT_MS = 5;          // その間隔 [ms]
constexpr uint32_t CH_VERIFY_MS = 4000;       // 切り替えた後、全機の合図を待つ時間 [ms]
constexpr uint32_t CH_PREP_VALID_MS = 5000;   // 予告の有効期間 [ms]
constexpr uint32_t CH_FOLLOW_MS = 2000;       // 予告の後、送り主がこれだけ黙ったら移ったとみなす [ms]

constexpr float TX_POWER_MIN_DBM = 2.0f;
constexpr float TX_POWER_MAX_DBM = 20.0f;
constexpr float QDBM_PER_DBM = 4.0f;  // esp_wifi の出力の単位は 0.25 dBm

constexpr uint8_t BROADCAST_ADDR[ESP_NOW_ETH_ALEN] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

// ---- 電波の形（リトルエンディアン） --------------------------------------------

// CSI 用の電波。1 対 1 のファーム（"CSIT"）とは識別子が違い、互いに無視する。署名は付けない
// （中身は計測の番号だけ。命令には使わない）
constexpr uint32_t DATA_MAGIC = 0x4E495343;  // "CSIN"
constexpr uint16_t DATA_VERSION = 1;
struct __attribute__((packed)) DataPacket {
  uint32_t magic;
  uint16_t version;
  uint16_t gid;     // グループ番号
  uint8_t node;     // 機番号
  int8_t tx_qdbm;   // 送信出力の上限 [0.25 dBm]
  int8_t temp_c;    // チップの温度 [℃]（内蔵センサーの目安）
  uint8_t reserved;
  uint32_t boot;    // 起動回数
  uint32_t seq;     // 連番（起動で 0 に戻る。送れなくても進める）
  uint32_t tx_ms;   // 送信時刻 [ms]（millis）
};

constexpr uint32_t CTRL_MAGIC = 0x47495343;  // "CSIG"
constexpr uint16_t CTRL_VERSION = 3;         // 1 対 1 の制御（版 2）とは形が違う
enum CtrlCmd : uint8_t {
  CTRL_HELLO = 1,      // 合図（arg = 今のチャンネル）
  CTRL_CH_PREP = 2,    // 予告: このチャンネルに移れるか（arg = チャンネル、ref = 予告の番号）
  CTRL_CH_ACK = 3,     // 了解（arg = 予告した機番号、ref = 予告の番号）
  CTRL_CH_COMMIT = 4,  // 実行（ref = 予告の番号）
  CTRL_CH_ABORT = 5,   // 取りやめ（ref = 予告の番号）
};
struct __attribute__((packed)) CtrlPacket {
  uint32_t magic;
  uint16_t version;
  uint16_t gid;
  uint8_t node;
  uint8_t cmd;
  uint16_t arg;
  uint32_t ref;
  uint32_t boot;  // 送り元の起動回数
  uint32_t ctr;   // 送り元の通し番号（1〜。送り直しでも進める）
  uint8_t tag[csi_auth::TAG_LEN];
};
constexpr size_t CTRL_SIGNED_LEN = offsetof(CtrlPacket, tag);

// ESP-NOW のフレーム（802.11 の Action・ベンダ固有）の中の位置 [byte]
constexpr uint8_t FRAME_CTRL_ACTION = 0xD0;
constexpr size_t FRAME_ADDR2 = 10;  // 送信元 MAC
constexpr size_t FRAME_CATEGORY = 24;
constexpr uint8_t CATEGORY_VENDOR = 127;
constexpr size_t FRAME_ELEMENT_ID = 32;
constexpr uint8_t ELEMENT_VENDOR = 221;
constexpr size_t FRAME_ELEMENT_OUI = 34;
constexpr uint8_t ESPRESSIF_OUI[3] = {0x18, 0xFE, 0x34};
constexpr size_t FRAME_ELEMENT_TYPE = 37;
constexpr uint8_t ELEMENT_TYPE_ESPNOW = 4;
constexpr size_t FRAME_BODY = 39;

// ---- 状態 -----------------------------------------------------------------

static csi_group::State g_group;            // setup で読む。以後 seen・role だけ loop が変える
static uint8_t g_mac[csi_group::MAC_LEN] = {};
static uint8_t g_channel = HOME_CHANNEL;    // loop だけが書く
static int8_t g_tx_qdbm = 0;                // 今の出力の上限 [0.25 dBm]
static volatile int8_t g_temp_c = 0;        // チップの温度 [℃]（loop が 1 秒ごとに読む）

static inline uint16_t node_bit(uint8_t node) { return static_cast<uint16_t>(1u << (node - 1)); }

// 送信（送信タスクが書く）
static volatile uint32_t g_seq = 0;
static volatile uint32_t g_send_err = 0;    // esp_now_send が断った数
static volatile uint32_t g_cb_ok = 0;
static volatile uint32_t g_cb_fail = 0;
static volatile uint32_t g_send_interval_us = US_PER_SEC / SEND_RATE_HZ;

// 他の機ごとの状況（Wi-Fi タスクが書き、loop が読む。添字 = 機番号 - 1）
struct Peer {
  volatile uint32_t frames = 0;    // CSI 用の電波を受けた数（今のチャンネル）
  volatile uint32_t csi = 0;       // その CSI の数（合図などの制御パケットの分も含む）
  volatile uint32_t ctrl_csi = 0;  // うち制御パケットの分（書き出しタスクが数える。行にしない）
  volatile uint32_t missing = 0;   // 飛んだ連番の数
  volatile uint32_t restarts = 0;  // 起動回数が変わった数
  volatile uint32_t boot = 0;      // 電波に載っていた起動回数
  volatile uint32_t seq = 0;       // 最後の連番
  volatile bool have = false;      // 1 回でも受けた
  volatile int8_t rssi_dbm = 0;
  volatile int8_t tx_qdbm = 0;
  volatile int8_t temp_c = 0;
  volatile uint32_t hello_ms = 0;  // 署名の合った制御パケットを最後に受けた時刻 [ms]
  volatile bool hello = false;
};
static Peer g_peers[MAX_NODES];

// 計数
static volatile uint32_t g_matched = 0;        // グループの他の機からの CSI（制御パケットの分も含む）
static volatile uint32_t g_ctrl_csi = 0;       // うち制御パケットの分（計測の行にしない）
static volatile uint32_t g_other = 0;          // それ以外からの CSI（出さない）
static volatile uint32_t g_dropped = 0;        // キューがあふれて捨てた数
static volatile uint32_t g_odd_len = 0;        // HT-LTF を取り出せない長さの CSI（出さない）
static volatile uint32_t g_written = 0;        // 書いた行
static volatile uint32_t g_skipped = 0;        // 段の決まりで省いた数
static volatile uint32_t g_frames = 0;
static volatile uint32_t g_parse_fail = 0;     // 一覧の機からだが、読めない電波
static volatile uint32_t g_seq_unmatched = 0;  // 連番の対応が取れなかった CSI
static volatile uint32_t g_ctrl_ok = 0;
static volatile uint32_t g_ctrl_bad = 0;       // 署名・版・グループの合わない制御パケット
static volatile uint32_t g_ctrl_replay = 0;    // 流し直しとして捨てた数
static volatile uint32_t g_ctrl_unknown = 0;   // 一覧に無い機からの制御パケット

static volatile uint8_t g_step = 1;  // 保存を省く段
static bool g_step_auto = true;

// 制御パケット（受信コールバック → loop）
struct CtrlEvent {
  uint8_t node;
  uint8_t cmd;
  uint16_t arg;
  uint32_t ref;
};
constexpr UBaseType_t CTRL_QUEUE_DEPTH = 32;
static QueueHandle_t g_ctrl_queue = nullptr;
static csi_group::Last g_last[MAX_NODES];     // 受信コールバックだけが読み書きする
static volatile uint32_t g_seen_boot[MAX_NODES] = {};  // 署名を確かめた起動回数（loop が NVS に写す）
// チャンネルの変更（自分が始めたとき）
static volatile uint32_t g_ack_ref = 0;       // 待っている予告の番号（0 = 待っていない）
static volatile uint16_t g_ack_mask = 0;      // 了解した機
static volatile uint16_t g_here_mask = 0;     // 今のチャンネルで合図を聞いた機

// ---- 出力（1 行 1 回の書き込み。書き出しタスクの行と混ざらないように） --------------------

constexpr size_t LOG_LINE_MAX = 640;  // [byte]

static void note_printf(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
static void note_printf(const char *fmt, ...) {
  char buf[LOG_LINE_MAX];
  va_list ap;
  va_start(ap, fmt);
  const int n = vsnprintf(buf, sizeof(buf), fmt, ap);
  va_end(ap);
  if (n <= 0) return;
  Serial.write(reinterpret_cast<const uint8_t *>(buf),
               static_cast<size_t>(n) < sizeof(buf) ? static_cast<size_t>(n) : sizeof(buf) - 1);
}

// 初期化の失敗: 黙って進まず、理由を出し続けて止まる
[[noreturn]] static void halt(const char *what, esp_err_t err) {
  for (;;) {
    Serial.printf("# FATAL: %s failed: %s (0x%x)\n", what, esp_err_to_name(err), err);
    delay(HALT_REPEAT_MS);
  }
}

static void check(esp_err_t err, const char *what) {
  if (err != ESP_OK) halt(what, err);
}

// CRC32（IEEE 802.3。Python の zlib.crc32 と同じ値）
static uint32_t crc32_ieee(const uint8_t *data, size_t len) {
  constexpr uint32_t POLY_REFLECTED = 0xEDB88320;
  uint32_t crc = 0xFFFFFFFF;
  for (size_t i = 0; i < len; i++) {
    crc ^= data[i];
    for (int bit = 0; bit < 8; bit++) crc = (crc >> 1) ^ (POLY_REFLECTED & (0u - (crc & 1u)));
  }
  return ~crc;
}

// ---- 連番の対応づけ ----------------------------------------------------------
// CSI コールバックには中身が渡らないので、プロミスキャス受信で連番を読み、受信時刻
// （rx_ctrl.timestamp。同じ電波なら完全に一致する）で対応づける。

constexpr size_t SEQ_RING_SIZE = 128;      // 毎秒 800 発で 0.16 秒分
constexpr uint32_t SEQ_WAIT_RETRIES = 3;   // 見つからないとき待ち直す回数（1 tick ずつ）
struct SeqEntry {
  uint32_t rx_us;
  uint32_t seq;
  uint8_t node;
  bool ctrl;  // 制御パケット（連番は無い）
};
static SeqEntry g_seq_ring[SEQ_RING_SIZE];
static uint32_t g_seq_count = 0;
static portMUX_TYPE g_seq_mux = portMUX_INITIALIZER_UNLOCKED;

static void remember_seq(uint32_t rx_us, uint32_t seq, uint8_t node, bool ctrl) {
  portENTER_CRITICAL(&g_seq_mux);
  g_seq_ring[g_seq_count % SEQ_RING_SIZE] = {rx_us, seq, node, ctrl};
  g_seq_count++;
  portEXIT_CRITICAL(&g_seq_mux);
}

static bool find_seq(uint32_t rx_us, uint8_t node, uint32_t *seq, bool *ctrl) {
  bool found = false;
  portENTER_CRITICAL(&g_seq_mux);
  const uint32_t n = g_seq_count < SEQ_RING_SIZE ? g_seq_count : SEQ_RING_SIZE;
  for (uint32_t i = 0; i < n; i++) {
    const SeqEntry &e = g_seq_ring[(g_seq_count - 1 - i) % SEQ_RING_SIZE];
    if (e.rx_us == rx_us && e.node == node) {
      *seq = e.seq;
      *ctrl = e.ctrl;
      found = true;
      break;
    }
  }
  portEXIT_CRITICAL(&g_seq_mux);
  return found;
}

// ---- 受信（Wi-Fi タスク。重い処理をしない） ---------------------------------------

constexpr uint32_t SEQ_GAP_MAX = 100000;  // これより大きい飛びは数えない

static void count_frame(Peer &peer, const DataPacket &d) {
  if (peer.have && d.boot == peer.boot) {
    const uint32_t gap = d.seq - peer.seq;
    if (gap >= 1 && gap <= SEQ_GAP_MAX) peer.missing += gap - 1;
  } else if (peer.have) {
    peer.restarts++;
  }
  peer.boot = d.boot;
  peer.seq = d.seq;
  peer.tx_qdbm = d.tx_qdbm;
  peer.temp_c = d.temp_c;
  peer.frames++;
  peer.have = true;
}

static void on_promiscuous(void *buf, wifi_promiscuous_pkt_type_t type) {
  if (buf == nullptr || type != WIFI_PKT_MGMT || !g_group.ok) return;
  const auto *pkt = static_cast<const wifi_promiscuous_pkt_t *>(buf);
  const uint8_t *f = pkt->payload;
  const size_t len = pkt->rx_ctrl.sig_len;
  if (len < FRAME_ADDR2 + csi_group::MAC_LEN) return;
  const uint8_t node = csi_group::node_of(g_group.cfg, f + FRAME_ADDR2);
  if (node == 0 || node == g_group.cfg.node) return;
  uint32_t magic = 0;
  if (len >= FRAME_BODY + sizeof(magic)) memcpy(&magic, f + FRAME_BODY, sizeof(magic));
  if (magic == CTRL_MAGIC) {  // 中身は on_espnow_recv が読む。ここでは CSI を行にしない印だけを残す
    remember_seq(pkt->rx_ctrl.timestamp, 0, node, true);
    return;
  }
  DataPacket d;
  if (len < FRAME_BODY + sizeof(d) || f[0] != FRAME_CTRL_ACTION ||
      f[FRAME_CATEGORY] != CATEGORY_VENDOR || f[FRAME_ELEMENT_ID] != ELEMENT_VENDOR ||
      memcmp(f + FRAME_ELEMENT_OUI, ESPRESSIF_OUI, sizeof(ESPRESSIF_OUI)) != 0 ||
      f[FRAME_ELEMENT_TYPE] != ELEMENT_TYPE_ESPNOW || magic != DATA_MAGIC) {
    g_parse_fail++;
    return;
  }
  memcpy(&d, f + FRAME_BODY, sizeof(d));
  if (d.version != DATA_VERSION || d.gid != g_group.cfg.gid || d.node != node) {
    g_parse_fail++;
    return;
  }
  if (pkt->rx_ctrl.channel == g_channel) {  // 切り替えの直後に届く前のチャンネルの分は数えない
    g_frames++;
    count_frame(g_peers[node - 1], d);
  }
  remember_seq(pkt->rx_ctrl.timestamp, d.seq, node, false);
}

// 制御パケット: 一覧 → 版・グループ → 署名 → 流し直し の順に確かめ、通ったものだけを loop に渡す
static void on_espnow_recv(const uint8_t *mac, const uint8_t *data, int len) {
  if (mac == nullptr || data == nullptr || len < static_cast<int>(sizeof(uint32_t))) return;
  uint32_t magic = 0;
  memcpy(&magic, data, sizeof(magic));
  if (magic != CTRL_MAGIC || !g_group.ok) return;
  const uint8_t node = csi_group::node_of(g_group.cfg, mac);
  if (node == 0 || node == g_group.cfg.node) {
    g_ctrl_unknown++;
    return;
  }
  CtrlPacket c;
  if (len != static_cast<int>(sizeof(c))) {
    g_ctrl_bad++;
    return;
  }
  memcpy(&c, data, sizeof(c));
  if (c.version != CTRL_VERSION || c.gid != g_group.cfg.gid || c.node != node ||
      !csi_auth::verify(g_group.key, reinterpret_cast<const uint8_t *>(&c), CTRL_SIGNED_LEN, c.tag)) {
    g_ctrl_bad++;
    return;
  }
  csi_group::Last &last = g_last[node - 1];
  if (!csi_group::fresh(last, c.boot, c.ctr)) {
    g_ctrl_replay++;
    return;
  }
  last.boot = c.boot;
  last.ctr = c.ctr;
  g_seen_boot[node - 1] = c.boot;
  g_ctrl_ok++;
  Peer &peer = g_peers[node - 1];
  peer.hello_ms = millis();
  peer.hello = true;
  if (c.cmd == CTRL_HELLO) {
    if (c.arg == g_channel) g_here_mask |= node_bit(node);
    return;
  }
  if (c.cmd == CTRL_CH_ACK) {
    if (g_ack_ref != 0 && c.arg == g_group.cfg.node && c.ref == g_ack_ref) g_ack_mask |= node_bit(node);
    return;
  }
  const CtrlEvent ev = {node, c.cmd, c.arg, c.ref};
  xQueueSend(g_ctrl_queue, &ev, 0);  // あふれたら捨てる（送る側が繰り返す）
}

// キューに積む 1 件。HT-LTF の 1 区間（64 サブキャリア × [虚部, 実部]）だけを写す
constexpr uint16_t LTF_BYTES = 128;
constexpr UBaseType_t QUEUE_DEPTH = 64;  // 毎秒 800 発で 80 ms 分
struct CsiRecord {
  uint32_t rx_us;
  int8_t rssi_dbm;
  int8_t noise_floor_dbm;
  uint8_t channel;
  uint8_t secondary;
  uint8_t sig_mode;
  uint8_t mcs;
  uint8_t cwb;
  uint8_t stbc;
  uint8_t sgi;
  uint8_t first_word_invalid;
  uint8_t node;
  int8_t buf[LTF_BYTES];
};
static QueueHandle_t g_queue = nullptr;

static void on_csi(void *ctx, wifi_csi_info_t *info) {
  (void)ctx;
  if (info == nullptr || info->buf == nullptr) return;
  const uint8_t node = g_group.ok ? csi_group::node_of(g_group.cfg, info->mac) : 0;
  if (node == 0) {
    g_other++;
    return;
  }
  const wifi_pkt_rx_ctrl_t &rx = info->rx_ctrl;
  g_peers[node - 1].rssi_dbm = rx.rssi;
  if ((g_group.role & csi_group::ROLE_RX) == 0) return;
  // LLTF + HT-LTF（256 バイト以上）のうち HT-LTF を使う。全機が HT20 で送るので、他の長さは来ないはず
  if (info->len < 2 * LTF_BYTES) {
    g_odd_len++;
    return;
  }
  g_matched++;
  g_peers[node - 1].csi++;
  CsiRecord rec;
  rec.rx_us = rx.timestamp;
  rec.rssi_dbm = rx.rssi;
  rec.noise_floor_dbm = rx.noise_floor;
  rec.channel = rx.channel;
  rec.secondary = rx.secondary_channel;
  rec.sig_mode = rx.sig_mode;
  rec.mcs = rx.mcs;
  rec.cwb = rx.cwb;
  rec.stbc = rx.stbc;
  rec.sgi = rx.sgi;
  rec.first_word_invalid = info->first_word_invalid ? 1 : 0;
  rec.node = node;
  memcpy(rec.buf, info->buf + LTF_BYTES, LTF_BYTES);
  if (xQueueSend(g_queue, &rec, 0) != pdTRUE) g_dropped++;
}

static void on_sent(const uint8_t *mac, esp_now_send_status_t status) {
  (void)mac;
  if (status == ESP_NOW_SEND_SUCCESS) {
    g_cb_ok++;
  } else {
    g_cb_fail++;
  }
}

// ---- 書き出しタスク ----------------------------------------------------------
// 1 行の形は firmware/csi-rx の format=3 と同じ（README の「出力」）。

constexpr uint16_t FORMAT_VERSION = 3;
constexpr uint32_t WRITER_STACK = 4096;  // [byte]
constexpr UBaseType_t WRITER_PRIORITY = 1;

static void writer_task(void *arg) {
  (void)arg;
  static const char HEX_DIGITS[] = "0123456789abcdef";
  static char line[96 + 2 * LTF_BYTES + 16];
  CsiRecord rec;
  for (;;) {
    if (xQueueReceive(g_queue, &rec, portMAX_DELAY) != pdTRUE) continue;
    uint32_t seq = 0;
    bool ctrl = false;
    bool matched = find_seq(rec.rx_us, rec.node, &seq, &ctrl);
    for (uint32_t r = 0; !matched && r < SEQ_WAIT_RETRIES; r++) {
      vTaskDelay(1);
      matched = find_seq(rec.rx_us, rec.node, &seq, &ctrl);
    }
    if (matched && ctrl) {
      g_ctrl_csi++;
      g_peers[rec.node - 1].ctrl_csi++;
      continue;
    }
    const uint8_t step = g_step;
    if (!matched) g_seq_unmatched++;
    // 文字にする前に省く。番号が分からない行は、省く間は残す番か決められないので出さない
    if (step > 1 && (!matched || !csi_group::keep(seq, step))) {
      g_skipped++;
      continue;
    }
    const uint8_t *m = g_group.cfg.macs[rec.node - 1];
    int pos = snprintf(line, sizeof(line),
                       "CSI,%lu,%02x%02x%02x%02x%02x%02x,%lld,%d,%d,%u,%u,%u,%u,%u,%u,%u,%u,htltf,%u,",
                       (unsigned long)rec.rx_us, m[0], m[1], m[2], m[3], m[4], m[5],
                       matched ? static_cast<long long>(seq) : -1LL, rec.rssi_dbm,
                       rec.noise_floor_dbm, rec.channel, rec.secondary, rec.sig_mode, rec.mcs,
                       rec.cwb, rec.stbc, rec.sgi, rec.first_word_invalid, LTF_BYTES);
    for (uint16_t i = 0; i < LTF_BYTES; i++) {
      const uint8_t b = static_cast<uint8_t>(rec.buf[i]);
      line[pos++] = HEX_DIGITS[b >> 4];
      line[pos++] = HEX_DIGITS[b & 0x0F];
    }
    const uint32_t crc = crc32_ieee(reinterpret_cast<const uint8_t *>(line), pos);
    pos += snprintf(line + pos, sizeof(line) - pos, "*%08lx\n", (unsigned long)crc);
    Serial.write(reinterpret_cast<const uint8_t *>(line), static_cast<size_t>(pos));
    g_written++;
  }
}

// ---- 送信タスク --------------------------------------------------------------
// loop はシリアルの書き出しや命令で待つことがあるので、送信は別のタスクで間隔を守る。

constexpr uint32_t SENDER_STACK = 3072;  // [byte]
constexpr UBaseType_t SENDER_PRIORITY = 5;
constexpr BaseType_t SENDER_CORE = 1;    // Wi-Fi のタスクはコア 0

static void sender_task(void *arg) {
  (void)arg;
  TickType_t wake = xTaskGetTickCount();
  uint32_t carry_us = 0;
  for (;;) {
    // 1 ms に満たない端数は次に繰り越し、平均の回数を合わせる
    carry_us += g_send_interval_us;
    vTaskDelayUntil(&wake, carry_us / US_PER_TICK);
    carry_us %= US_PER_TICK;
    if ((g_group.role & csi_group::ROLE_TX) == 0) continue;
    const uint32_t seq = g_seq;
    const DataPacket d = {DATA_MAGIC, DATA_VERSION, g_group.cfg.gid, g_group.cfg.node, g_tx_qdbm,
                          g_temp_c, 0, g_group.boot, seq, millis()};
    if (esp_now_send(BROADCAST_ADDR, reinterpret_cast<const uint8_t *>(&d), sizeof(d)) != ESP_OK) {
      g_send_err++;
    }
    g_seq = seq + 1;  // 失敗しても進める（受ける側では欠番として見える）
  }
}

// ---- 初期化 ----------------------------------------------------------------

static float tx_power_dbm() {
  int8_t q = 0;
  if (esp_wifi_get_max_tx_power(&q) != ESP_OK) return -1.0f;
  g_tx_qdbm = q;
  return q / QDBM_PER_DBM;
}

static void setup_radio() {
  WiFi.mode(WIFI_STA);  // どこにも接続しない
  WiFi.disconnect();
  check(esp_wifi_set_ps(WIFI_PS_NONE), "esp_wifi_set_ps");
  check(esp_wifi_set_protocol(WIFI_IF_STA, WIFI_PROTOCOL_11B | WIFI_PROTOCOL_11G | WIFI_PROTOCOL_11N),
        "esp_wifi_set_protocol");
  check(esp_wifi_set_bandwidth(WIFI_IF_STA, WIFI_BW_HT20), "esp_wifi_set_bandwidth");
  check(esp_wifi_set_country_code(COUNTRY_CODE, false), "esp_wifi_set_country_code");
  check(esp_wifi_set_promiscuous(true), "esp_wifi_set_promiscuous");
  check(esp_wifi_set_channel(g_channel, WIFI_SECOND_CHAN_NONE), "esp_wifi_set_channel");

  wifi_csi_config_t csi = {};
  csi.lltf_en = true;
  csi.htltf_en = true;
  csi.stbc_htltf2_en = true;
  csi.ltf_merge_en = false;       // LLTF と HT-LTF を平均しない
  csi.channel_filter_en = false;  // 隣のサブキャリアと平滑化しない
  csi.manu_scale = false;
  check(esp_wifi_set_csi_config(&csi), "esp_wifi_set_csi_config");
  check(esp_wifi_set_csi_rx_cb(on_csi, nullptr), "esp_wifi_set_csi_rx_cb");
  wifi_promiscuous_filter_t filter = {};
  filter.filter_mask = WIFI_PROMIS_FILTER_MASK_MGMT;  // ESP-NOW は管理フレーム
  check(esp_wifi_set_promiscuous_filter(&filter), "esp_wifi_set_promiscuous_filter");
  check(esp_wifi_set_promiscuous_rx_cb(on_promiscuous), "esp_wifi_set_promiscuous_rx_cb");

  check(esp_now_init(), "esp_now_init");
  check(esp_wifi_config_espnow_rate(WIFI_IF_STA, PHY_RATE), "esp_wifi_config_espnow_rate");
  check(esp_now_register_send_cb(on_sent), "esp_now_register_send_cb");
  check(esp_now_register_recv_cb(on_espnow_recv), "esp_now_register_recv_cb");
  esp_now_peer_info_t peer = {};
  memcpy(peer.peer_addr, BROADCAST_ADDR, ESP_NOW_ETH_ALEN);
  peer.channel = 0;  // 今のチャンネルで送る
  peer.ifidx = WIFI_IF_STA;
  peer.encrypt = false;  // ブロードキャストは暗号化できない。制御は署名で守る
  check(esp_now_add_peer(&peer), "esp_now_add_peer");
  tx_power_dbm();
}

// 自分以外で最も小さい機番号（見出しで「主の送信機」とする機。いなければ 0）
static uint8_t first_peer() {
  for (uint8_t n = 1; n <= MAX_NODES; n++) {
    if (n != g_group.cfg.node && !csi_group::is_zero_mac(g_group.cfg.macs[n - 1])) return n;
  }
  return 0;
}

static void format_mac(char out[13], const uint8_t mac[csi_group::MAC_LEN]) {
  snprintf(out, 13, "%02x%02x%02x%02x%02x%02x", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}

// 起動時の見出し。先頭の 2 行と # tx の行は csi-rx と同じ形（PC 側の読み取りをそのまま使うため）
static void print_header() {
  char mac[13];
  char peer[13] = "000000000000";
  format_mac(mac, g_mac);
  const uint8_t first = first_peer();
  if (first != 0) format_mac(peer, g_group.cfg.macs[first - 1]);
  note_printf("\n# CSI receiver format=%u\n", FORMAT_VERSION);
  note_printf("# mac=%s channel=%u tx_mac=%s baud=%lu country=%s role=node tx_power_dbm=%.2f fw=%s "
              "reset=%s test=%d\n",
              mac, g_channel, peer, (unsigned long)SERIAL_BAUD, COUNTRY_CODE, tx_power_dbm(),
              CSI_FW_VERSION, csi_boot::reset_reason_name(), CSI_NODE_TEST);
  if (!g_group.ok) {
    note_printf("# not_grouped reason=%s (set with csikit flash --group)\n", g_group.reason);
    return;
  }
  note_printf("# group gid=%04x node=%u nodes=%u roster=%u boot=%lu boots=%lu do=%s step=%u\n",
              g_group.cfg.gid, g_group.cfg.node, g_group.cfg.count, g_group.cfg.roster,
              (unsigned long)g_group.boot, (unsigned long)(g_group.boot - g_group.boot0),
              csi_group::role_name(g_group.role), g_step);
  for (uint8_t n = 1; n <= MAX_NODES; n++) {
    if (n == g_group.cfg.node || csi_group::is_zero_mac(g_group.cfg.macs[n - 1])) continue;
    format_mac(peer, g_group.cfg.macs[n - 1]);
    note_printf("# tx id=%u mac=%s name=N%u%s\n", n, peer, n, n == first ? " primary=1" : "");
  }
  note_printf("# columns=CSI,rx_us,tx,seq,rssi_dbm,noise_floor_dbm,channel,secondary,sig_mode,"
              "mcs,cwb,stbc,sgi,first_word_invalid,ltf,len,hex*crc32\n");
}

static uint8_t default_step() {
  return csi_group::auto_step(g_group.cfg.count > 0 ? g_group.cfg.count - 1u : 0u, SEND_RATE_HZ,
                              USB_ROWS_MAX);
}

static csi_buttons::Buttons g_buttons;

void setup() {
  Serial.setTxBufferSize(SERIAL_TX_BUFFER);
  Serial.setRxBufferSize(SERIAL_RX_BUFFER);
  Serial.begin(SERIAL_BAUD);
  delay(STARTUP_DELAY_MS);
  Serial.write('\n');  // 改行で終わらない ROM の起動ログと、次の行をつなげない

  g_queue = xQueueCreate(QUEUE_DEPTH, sizeof(CsiRecord));
  g_ctrl_queue = xQueueCreate(CTRL_QUEUE_DEPTH, sizeof(CtrlEvent));
  if (g_queue == nullptr || g_ctrl_queue == nullptr) halt("xQueueCreate", ESP_ERR_NO_MEM);

  g_group = csi_group::begin();  // 電波を出す前に起動回数を進める
  for (size_t i = 0; i < MAX_NODES; i++) {
    g_last[i].boot = g_group.seen[i];
    g_seen_boot[i] = g_group.seen[i];
  }
  g_step = default_step();
  if (g_group.channel >= CHANNEL_MIN && g_group.channel <= CHANNEL_MAX) g_channel = g_group.channel;
  setup_radio();
  check(esp_wifi_get_mac(WIFI_IF_STA, g_mac), "esp_wifi_get_mac");
  print_header();

  char label[8] = "N-";
  if (g_group.ok) snprintf(label, sizeof(label), "N%u", g_group.cfg.node);
  csi_lcd_begin(label, "CSI NODE", "fw " CSI_FW_VERSION);
  g_buttons.begin();

  if (xTaskCreate(writer_task, "csi_writer", WRITER_STACK, nullptr, WRITER_PRIORITY, nullptr) != pdPASS) {
    halt("xTaskCreate writer", ESP_ERR_NO_MEM);
  }
  if (g_group.ok && xTaskCreatePinnedToCore(sender_task, "csi_sender", SENDER_STACK, nullptr,
                                            SENDER_PRIORITY, nullptr, SENDER_CORE) != pdPASS) {
    halt("xTaskCreate sender", ESP_ERR_NO_MEM);
  }
  Serial.flush();
  check(esp_wifi_set_csi(true), "esp_wifi_set_csi");  // 見出しの後に
  csi_boot::start_loop_watchdog();
}

// ---- 制御パケットを送る（loop だけが呼ぶ。通し番号が前後しないように） --------------------

static CtrlPacket g_last_sent = {};  // 試験用（REPLAY）に残す

static void send_ctrl(uint8_t cmd, uint16_t arg, uint32_t ref) {
  static uint32_t s_ctr = 0;
  if (!g_group.ok) return;
  CtrlPacket c = {CTRL_MAGIC, CTRL_VERSION, g_group.cfg.gid, g_group.cfg.node, cmd, arg, ref,
                  g_group.boot, ++s_ctr, {}};
  if (!csi_auth::sign(g_group.key, reinterpret_cast<const uint8_t *>(&c), CTRL_SIGNED_LEN, c.tag)) return;
  esp_now_send(BROADCAST_ADDR, reinterpret_cast<const uint8_t *>(&c), sizeof(c));
  g_last_sent = c;
}

static void send_repeated(uint8_t cmd, uint16_t arg, uint32_t ref) {
  for (uint32_t i = 0; i < CH_REPEAT; i++) {
    send_ctrl(cmd, arg, ref);
    csi_boot::wait_ms(CH_REPEAT_MS);
  }
}

// ---- チャンネルの変更 ---------------------------------------------------------

static const char *apply_channel(uint8_t ch) {
  const esp_err_t err = esp_wifi_set_channel(ch, WIFI_SECOND_CHAN_NONE);
  if (err != ESP_OK) return esp_err_to_name(err);
  uint8_t primary = 0;
  wifi_second_chan_t second = WIFI_SECOND_CHAN_NONE;
  if (esp_wifi_get_channel(&primary, &second) != ESP_OK || primary != ch) return "verify_failed";
  g_here_mask = 0;
  g_channel = primary;
  return nullptr;
}

// 機番号の集まりを "2,3" の形で書く（空なら "-"）
static void format_nodes(char *out, size_t n, uint16_t mask) {
  size_t pos = 0;
  out[0] = '\0';
  for (uint8_t i = 1; i <= MAX_NODES && pos + 4 < n; i++) {
    if (mask & node_bit(i)) pos += snprintf(out + pos, n - pos, "%s%u", pos ? "," : "", i);
  }
  if (pos == 0) snprintf(out, n, "-");
}
constexpr size_t NODES_TEXT_LEN = 48;  // "1,2,…,16" が入る長さ

static uint16_t others_mask() {
  return csi_group::member_mask(g_group.cfg) & static_cast<uint16_t>(~node_bit(g_group.cfg.node));
}

// 自分が受けた予告（他の機が始めたとき）
static uint8_t g_prep_node = 0;  // 予告した機（0 = なし）
static uint8_t g_prep_channel = 0;
static uint32_t g_prep_ref = 0;
static uint32_t g_prep_ms = 0;

// CH: 全機に予告し、全機が了解したら切り替える。1 台でも欠けたら変えない。
static void command_channel(const char *arg) {
  unsigned long v = 0;
  if (!csi_group::parse_uint(arg, CHANNEL_MIN, CHANNEL_MAX, &v)) {
    note_printf("# err cmd=CH reason=out_of_range min=%u max=%u\n", CHANNEL_MIN, CHANNEL_MAX);
    return;
  }
  if (!g_group.ok) {
    note_printf("# err cmd=CH reason=no_key\n");
    return;
  }
  const uint8_t ch = static_cast<uint8_t>(v);
  const uint16_t want = others_mask();
  char missing[NODES_TEXT_LEN];
  g_prep_node = 0;  // 受けていた予告は捨てる（自分の命令を優先する）
  const uint32_t ref = esp_random() | 1u;  // 0 は「待っていない」の印
  g_ack_mask = 0;
  g_ack_ref = ref;
  uint32_t attempts = 0;
  while (attempts < CH_ATTEMPTS && (g_ack_mask & want) != want) {
    attempts++;
    send_ctrl(CTRL_CH_PREP, ch, ref);
    const uint32_t t0 = millis();
    while ((g_ack_mask & want) != want && millis() - t0 < CH_ACK_WAIT_MS) csi_boot::wait_ms(1);
  }
  g_ack_ref = 0;
  const uint16_t acked = g_ack_mask;
  if ((acked & want) != want) {
    send_repeated(CTRL_CH_ABORT, ch, ref);
    format_nodes(missing, sizeof(missing), want & ~acked);
    note_printf("# err cmd=CH reason=no_ack channel=%u missing=%s attempts=%lu stay=%u\n", ch, missing,
                (unsigned long)attempts, g_channel);
    return;
  }
  send_repeated(CTRL_CH_COMMIT, ch, ref);
  const char *reason = apply_channel(ch);
  if (reason != nullptr) {
    note_printf("# err cmd=CH reason=%s channel=%u\n", reason, ch);
    return;
  }
  // 全機の合図が新しいチャンネルで届くのを確かめる
  const uint32_t t0 = millis();
  uint32_t hello_ms = t0;
  while ((g_here_mask & want) != want && millis() - t0 < CH_VERIFY_MS) {
    if (millis() - hello_ms >= HELLO_INTERVAL_MS) {
      hello_ms = millis();
      send_ctrl(CTRL_HELLO, g_channel, 0);
    }
    csi_boot::wait_ms(1);
  }
  if ((g_here_mask & want) != want) {
    format_nodes(missing, sizeof(missing), want & ~g_here_mask);
    note_printf("# err cmd=CH reason=lost_nodes channel=%u missing=%s\n", g_channel, missing);
    return;
  }
  note_printf("# ack cmd=CH channel=%u nodes=%u attempts=%lu verify_ms=%lu\n", g_channel,
              g_group.cfg.count, (unsigned long)attempts, (unsigned long)(millis() - t0));
}

static void follow_channel(uint8_t ch, uint8_t from_node, const char *why) {
  const char *reason = apply_channel(ch);
  g_prep_node = 0;
  send_ctrl(CTRL_HELLO, g_channel, 0);  // 始めた機がすぐ確かめられるように
  note_printf("# channel now=%u by=%u why=%s result=%s\n", g_channel, from_node, why,
              reason == nullptr ? "ok" : reason);
}

static void handle_ctrl() {
  CtrlEvent ev;
  while (xQueueReceive(g_ctrl_queue, &ev, 0) == pdTRUE) {
    if (ev.cmd == CTRL_CH_PREP) {
      if (ev.arg < CHANNEL_MIN || ev.arg > CHANNEL_MAX) continue;
      // 別の機の予告を受けている間は、後から来た予告に了解しない（始めた機は了解が揃わず取りやめる）
      if (g_prep_node != 0 && (g_prep_node != ev.node || g_prep_ref != ev.ref) &&
          millis() - g_prep_ms < CH_PREP_VALID_MS) {
        continue;
      }
      g_prep_node = ev.node;
      g_prep_channel = static_cast<uint8_t>(ev.arg);
      g_prep_ref = ev.ref;
      g_prep_ms = millis();
      send_ctrl(CTRL_CH_ACK, ev.node, ev.ref);
    } else if (g_prep_node == ev.node && g_prep_ref == ev.ref) {
      if (ev.cmd == CTRL_CH_COMMIT) follow_channel(g_prep_channel, ev.node, "commit");
      if (ev.cmd == CTRL_CH_ABORT) g_prep_node = 0;
    }
  }
  if (g_prep_node == 0) return;
  // 実行をすべて聞き逃したとき: 予告した機が今のチャンネルから消えていたら、移ったとみなして追う
  const uint32_t now = millis();
  if (now - g_prep_ms >= CH_FOLLOW_MS &&
      now - g_peers[g_prep_node - 1].hello_ms >= CH_FOLLOW_MS) {
    follow_channel(g_prep_channel, g_prep_node, "silent");
  } else if (now - g_prep_ms >= CH_PREP_VALID_MS) {
    g_prep_node = 0;
  }
}

static bool peer_alive(uint8_t node, uint32_t within_ms) {
  const Peer &p = g_peers[node - 1];
  return p.hello && millis() - p.hello_ms < within_ms;
}

static uint16_t alive_mask() {
  uint16_t mask = 0;
  for (uint8_t n = 1; n <= MAX_NODES; n++) {
    if (peer_alive(n, PEER_LOST_MS)) mask |= node_bit(n);
  }
  return mask & others_mask();
}

// 全機が揃ったチャンネルを NVS に残す（変わったときだけ。次の起動はここから始める）
static void save_channel_if_complete() {
  const uint16_t want = others_mask();
  if (!g_group.ok || g_channel == g_group.channel || (g_here_mask & want) != want) return;
  g_group.channel = g_channel;  // 書けなくても繰り返さない
  if (!csi_group::save_channel(g_channel)) note_printf("# err cmd=prefs reason=channel\n");
}

// 番犬: 仲間が 1 台も見えない間、チャンネルを変えながら探す（再起動した機が、変更後のチャンネルにいる
// 仲間へ戻れるように）。待つ時間を乱数でずらし、探す機どうしがすれ違い続けないようにする。
static void check_watchdog() {
  static uint32_t s_since_ms = 0;
  static uint32_t s_wait_ms = WATCHDOG_MS;
  static uint32_t s_step = 0;
  const uint32_t now = millis();
  if (!g_group.ok || g_prep_node != 0 || alive_mask() != 0) {
    s_since_ms = now;
    s_wait_ms = WATCHDOG_MS;
    s_step = 0;
    return;
  }
  if (now - s_since_ms < s_wait_ms) return;
  s_since_ms = now;
  s_wait_ms = SEARCH_MIN_MS + esp_random() % SEARCH_JITTER_MS;
  const uint8_t from = g_channel;
  const uint8_t last = g_group.channel != 0 ? g_group.channel : HOME_CHANNEL;
  const uint8_t to = csi_group::search_channel(s_step++, HOME_CHANNEL, last, CHANNEL_MIN, CHANNEL_MAX);
  if (to == from) return;
  const char *reason = apply_channel(to);
  note_printf("# watchdog from=%u to=%u result=%s\n", from, to, reason == nullptr ? "ok" : reason);
}

// 他の機の起動回数が進んだら NVS に写す（機の再起動のたびに 1 回だけ）
static void save_seen_if_changed() {
  bool changed = false;
  for (size_t i = 0; i < MAX_NODES; i++) {
    const uint32_t boot = g_seen_boot[i];
    if (boot > g_group.seen[i]) {
      g_group.seen[i] = boot;
      changed = true;
    }
  }
  if (changed && !csi_group::save_seen(g_group.seen)) note_printf("# err cmd=prefs reason=seen\n");
}

// ---- シリアルの命令 ----------------------------------------------------------

static void command_who() {
  char mac[13];
  char peer[13] = "000000000000";
  format_mac(mac, g_mac);
  const uint8_t first = first_peer();
  if (first != 0) format_mac(peer, g_group.cfg.macs[first - 1]);
  note_printf("# who role=node mac=%s channel=%u format=%u tx_mac=%s auth=%s tx_power_dbm=%.2f fw=%s "
              "paired=%u gid=%04x node=%u nodes=%u roster=%u boot=%lu boots=%lu do=%s reason=%s\n",
              mac, g_channel, FORMAT_VERSION, peer, g_group.ok ? "on" : "off_no_key", tx_power_dbm(),
              CSI_FW_VERSION, g_group.ok ? 1u : 0u, g_group.cfg.gid, g_group.cfg.node,
              g_group.cfg.count, g_group.cfg.roster, (unsigned long)g_group.boot,
              (unsigned long)(g_group.boot - g_group.boot0), csi_group::role_name(g_group.role),
              g_group.reason);
}

static void command_mstat() {
  if (!g_group.ok) {
    note_printf("# err cmd=MSTAT reason=no_key\n");
    return;
  }
  const uint16_t want = others_mask();
  for (uint8_t n = 1; n <= MAX_NODES; n++) {
    if ((want & node_bit(n)) == 0) continue;
    const Peer &p = g_peers[n - 1];
    note_printf("# mstat node=%u state=%s heard_ms=%ld frames=%lu missing=%lu restarts=%lu boot=%lu "
                "rssi_dbm=%d\n",
                n, peer_alive(n, PEER_LOST_MS) ? "ok" : p.hello ? "lost" : "never",
                p.hello ? static_cast<long>(millis() - p.hello_ms) : -1L, (unsigned long)p.frames,
                (unsigned long)p.missing, (unsigned long)p.restarts, (unsigned long)p.boot, p.rssi_dbm);
  }
  char missing[NODES_TEXT_LEN];
  format_nodes(missing, sizeof(missing), want & ~alive_mask());
  note_printf("# ack cmd=MSTAT node=%u nodes=%u channel=%u missing=%s\n", g_group.cfg.node,
              g_group.cfg.count, g_channel, missing);
}

static void command_role(const char *arg) {
  uint8_t role = 0;
  if (strcmp(arg, "TX") == 0) role = csi_group::ROLE_TX;
  if (strcmp(arg, "RX") == 0) role = csi_group::ROLE_RX;
  if (strcmp(arg, "BOTH") == 0) role = csi_group::ROLE_BOTH;
  if (role == 0) {
    note_printf("# err cmd=ROLE reason=bad_arg\n");
    return;
  }
  if (!g_group.ok || !csi_group::save_role(role)) {
    note_printf("# err cmd=ROLE reason=%s\n", g_group.ok ? "nvs" : "no_key");
    return;
  }
  g_group.role = role;
  note_printf("# ack cmd=ROLE do=%s\n", csi_group::role_name(role));
}

static void command_step(const char *arg) {
  unsigned long v = 0;
  if (strcmp(arg, "AUTO") == 0) {
    g_step_auto = true;
    g_step = default_step();
  } else if (csi_group::parse_uint(arg, 1, csi_group::MAX_STEP, &v) && csi_group::valid_step(v)) {
    g_step_auto = false;
    g_step = static_cast<uint8_t>(v);
  } else {
    note_printf("# err cmd=STEP reason=bad_arg\n");
    return;
  }
  note_printf("# ack cmd=STEP step=%u auto=%u\n", g_step, g_step_auto ? 1u : 0u);
}

static void command_tx_power(const char *arg) {
  char *end = nullptr;
  const float dbm = strtof(arg, &end);
  if (end == arg || *end != '\0' || !(dbm >= TX_POWER_MIN_DBM && dbm <= TX_POWER_MAX_DBM)) {
    note_printf("# err cmd=TXP reason=out_of_range min=%.0f max=%.0f\n", TX_POWER_MIN_DBM,
                TX_POWER_MAX_DBM);
    return;
  }
  const esp_err_t err = esp_wifi_set_max_tx_power(static_cast<int8_t>(lroundf(dbm * QDBM_PER_DBM)));
  if (err != ESP_OK) {
    note_printf("# err cmd=TXP reason=%s\n", esp_err_to_name(err));
    return;
  }
  note_printf("# ack cmd=TXP want_dbm=%.2f dbm=%.2f\n", dbm, tx_power_dbm());
}

static void command_group_set(char *arg) {
  const size_t len = strlen(arg);  // 解釈で区切りに NUL が入るので、先に測る
  const char *reason = csi_group::store(arg, g_mac, g_group);
  memset(arg, 0, len);  // 命令の受け口に鍵を残さない
  if (reason != nullptr) {
    note_printf("# err cmd=GROUPSET reason=%s\n", reason);
    return;
  }
  note_printf("# ack cmd=GROUPSET restarting\n");
  csi_group::restart();
}

static void command_group_clear() {
  const char *reason = csi_group::clear();
  if (reason != nullptr) {
    note_printf("# err cmd=GROUPCLEAR reason=%s\n", reason);
    return;
  }
  note_printf("# ack cmd=GROUPCLEAR restarting\n");
  csi_group::restart();
}

#if CSI_NODE_TEST
constexpr unsigned long RATE_MIN_HZ = 10;
constexpr unsigned long RATE_MAX_HZ = 1000;

// 試験用: 送る回数を変える（1 台から毎秒 800 発 = 9 台相当の受信を試す）。再起動で 100 Hz に戻る
static void command_rate(const char *arg) {
  unsigned long hz = 0;
  if (!csi_group::parse_uint(arg, RATE_MIN_HZ, RATE_MAX_HZ, &hz)) {
    note_printf("# err cmd=RATE reason=out_of_range\n");
    return;
  }
  g_send_interval_us = US_PER_SEC / hz;
  note_printf("# ack cmd=RATE hz=%lu\n", hz);
}

// 試験用: 直前に送った制御パケットをそのまま流し直す（他の機の ctrl_replay が増えるはず）
static void command_replay() {
  esp_now_send(BROADCAST_ADDR, reinterpret_cast<const uint8_t *>(&g_last_sent), sizeof(g_last_sent));
  note_printf("# ack cmd=REPLAY ctr=%lu\n", (unsigned long)g_last_sent.ctr);
}

// 試験用: 署名だけが違う「実行」を送る（他の機の ctrl_bad が増え、チャンネルは変わらないはず）
static void command_forge() {
  CtrlPacket c = g_last_sent;
  c.cmd = CTRL_CH_PREP;
  c.arg = CHANNEL_MIN;
  c.ctr += 1000;
  esp_now_send(BROADCAST_ADDR, reinterpret_cast<const uint8_t *>(&c), sizeof(c));
  note_printf("# ack cmd=FORGE\n");
}
#endif

// 知らない命令に答えるときの名前。鍵の断片を画面に返さないよう、英大文字だけの短い語に限る
static void command_unknown(const char *line) {
  constexpr size_t NAME_MAX_LEN = 12;
  size_t n = 0;
  while (n <= NAME_MAX_LEN && line[n] >= 'A' && line[n] <= 'Z') n++;
  const bool plain = n > 0 && n <= NAME_MAX_LEN && (line[n] == '\0' || line[n] == ' ');
  note_printf("# err cmd=%.*s reason=unknown\n", plain ? static_cast<int>(n) : 1, plain ? line : "?");
}

static void handle_command(char *line) {
  if (strcmp(line, "WHO") == 0) {
    command_who();
  } else if (strcmp(line, "MSTAT") == 0) {
    command_mstat();
  } else if (strncmp(line, "CH ", 3) == 0) {
    command_channel(line + 3);
  } else if (strncmp(line, "ROLE ", 5) == 0) {
    command_role(line + 5);
  } else if (strncmp(line, "STEP ", 5) == 0) {
    command_step(line + 5);
  } else if (strncmp(line, "TXP ", 4) == 0) {
    command_tx_power(line + 4);
  } else if (strncmp(line, "GROUPSET ", 9) == 0) {
    command_group_set(line + 9);
  } else if (strcmp(line, "GROUPCLEAR") == 0) {
    command_group_clear();
  } else if (strcmp(line, "REBOOT") == 0) {
    note_printf("# ack cmd=REBOOT restarting\n");
    csi_group::restart();
  } else if (strcmp(line, "WDTTEST") == 0) {
    note_printf("# wdt_test block_ms=%lu\n", (unsigned long)WDT_TEST_BLOCK_MS);
    Serial.flush();
    delay(WDT_TEST_BLOCK_MS);  // ウォッチドッグが働けば、ここで再起動する
    note_printf("# wdt_test survived (watchdog did not fire)\n");
#if CSI_NODE_TEST
  } else if (strncmp(line, "RATE ", 5) == 0) {
    command_rate(line + 5);
  } else if (strcmp(line, "REPLAY") == 0) {
    command_replay();
  } else if (strcmp(line, "FORGE") == 0) {
    command_forge();
#endif
  } else {
    command_unknown(line);
  }
}

// 届いた分だけ読み、改行で 1 命令にする（待たない）
static void poll_commands() {
  static char s_buf[COMMAND_MAX_LEN + 1];
  static size_t s_len = 0;
  static bool s_overflow = false;
  while (Serial.available() > 0) {
    const int c = Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      s_buf[s_len] = '\0';
      if (s_overflow) {
        note_printf("# err cmd=? reason=too_long max=%u\n", (unsigned)COMMAND_MAX_LEN);
      } else if (s_len > 0) {
        handle_command(s_buf);
      }
      s_len = 0;
      s_overflow = false;
    } else if (s_len < COMMAND_MAX_LEN) {
      s_buf[s_len++] = static_cast<char>(c);
    } else {
      s_overflow = true;
    }
  }
}

// ---- 1 秒ごとの報告と液晶 ------------------------------------------------------

// 書き出しが追いつかない秒が続いたら 1 段下げる（AUTO のときだけ。戻すのは STEP AUTO か再起動）
static void adjust_step(uint32_t new_drops) {
  static uint32_t s_bad_sec = 0;
  s_bad_sec = new_drops > 0 ? s_bad_sec + 1 : 0;
  if (!g_step_auto || s_bad_sec < STEP_DOWN_AFTER || g_step >= csi_group::MAX_STEP) return;
  s_bad_sec = 0;
  const uint8_t from = g_step;
  g_step = from * 2;
  note_printf("# step from=%u to=%u reason=dropped\n", from, g_step);
}

static void post_lcd(float send_hz, float recv_hz, const float loss_pct) {
  CsiLcdStatus st = {};
  const uint8_t alive = static_cast<uint8_t>(__builtin_popcount(alive_mask()) + 1);
  char missing[NODES_TEXT_LEN];
  if (!g_group.ok) {
    const bool fresh_board = strcmp(g_group.reason, "not_grouped") == 0;
    st.level = fresh_board ? CSI_LCD_WARN : CSI_LCD_ERROR;
    snprintf(st.state, sizeof(st.state), fresh_board ? "NOT GROUPED" : "NVS ERROR");
  } else if (alive < g_group.cfg.count) {
    st.level = CSI_LCD_WARN;
    format_nodes(missing, sizeof(missing), others_mask() & ~alive_mask());
    snprintf(st.state, sizeof(st.state), "%u/%u  no %.10s", alive, g_group.cfg.count, missing);
  } else {
    st.level = CSI_LCD_OK;
    snprintf(st.state, sizeof(st.state), "%u/%u OK", alive, g_group.cfg.count);
  }
  snprintf(st.lines[0], sizeof(st.lines[0]), "%02x:%02x:%02x:%02x:%02x:%02x", g_mac[0], g_mac[1],
           g_mac[2], g_mac[3], g_mac[4], g_mac[5]);
  snprintf(st.lines[1], sizeof(st.lines[1]), "CH %u  %s  1/%u", g_channel,
           csi_group::role_name(g_group.role), g_step);
  snprintf(st.lines[2], sizeof(st.lines[2]), "send %.0f  recv %.0f Hz", send_hz, recv_hz);
  snprintf(st.lines[3], sizeof(st.lines[3]), "loss %.1f%%  drop %lu", loss_pct, (unsigned long)g_dropped);
  snprintf(st.lines[4], sizeof(st.lines[4]), "boot %lu  gid %04x",
           (unsigned long)(g_group.boot - g_group.boot0), g_group.cfg.gid);
  csi_lcd_format_uptime(st.lines[5], sizeof(st.lines[5]), millis());
  csi_lcd_post(st);
}

static void report(uint32_t elapsed_ms) {
  static uint32_t s_matched = 0;
  static uint32_t s_dropped = 0;
  static uint32_t s_seq = 0;
  static uint32_t s_frames[MAX_NODES] = {};
  static uint32_t s_missing[MAX_NODES] = {};
  const uint32_t ctrl_csi = g_ctrl_csi;
  const uint32_t matched = g_matched - ctrl_csi;
  const uint32_t dropped = g_dropped;
  const uint32_t seq = g_seq;
  const float per_sec = 1000.0f / elapsed_ms;
  // 読む間に 1 件ずれて負になることがあるので、符号つきで引く
  const float recv_hz = static_cast<int32_t>(matched - s_matched) * per_sec;
  const float send_hz = (seq - s_seq) * per_sec;
  g_temp_c = static_cast<int8_t>(lroundf(temperatureRead()));
  const uint8_t first = first_peer();
  const bool first_ok = first != 0 && g_peers[first - 1].have;
  note_printf("# stats rate_hz=%.1f matched=%lu other=%lu dropped=%lu truncated=%lu written=%lu "
              "frames=%lu parse_fail=%lu seq_unmatched=%lu ctrl_csi=%lu channel=%u step=%u skipped=%lu "
              "ctrl_ok=%lu ctrl_bad=%lu ctrl_replay=%lu ctrl_unknown=%lu peer_tx_power_dbm=%.2f "
              "heap_free=%u temp_c=%d\n",
              recv_hz, (unsigned long)matched, (unsigned long)g_other, (unsigned long)dropped,
              (unsigned long)g_odd_len, (unsigned long)g_written, (unsigned long)g_frames,
              (unsigned long)g_parse_fail, (unsigned long)g_seq_unmatched, (unsigned long)ctrl_csi,
              g_channel, g_step,
              (unsigned long)g_skipped, (unsigned long)g_ctrl_ok, (unsigned long)g_ctrl_bad,
              (unsigned long)g_ctrl_replay, (unsigned long)g_ctrl_unknown,
              first_ok ? g_peers[first - 1].tx_qdbm / QDBM_PER_DBM : -1.0f,
              (unsigned)ESP.getFreeHeap(), g_temp_c);
  float loss_pct = 0.0f;
  if (g_group.ok) {
    note_printf("# send node=%u boot=%lu seq=%lu rate_hz=%.1f cb_ok=%lu cb_fail=%lu send_err=%lu\n",
                g_group.cfg.node, (unsigned long)g_group.boot, (unsigned long)seq, send_hz,
                (unsigned long)g_cb_ok, (unsigned long)g_cb_fail, (unsigned long)g_send_err);
    uint32_t sum_frames = 0;
    uint32_t sum_missing = 0;
    for (uint8_t n = 1; n <= MAX_NODES; n++) {
      if ((others_mask() & node_bit(n)) == 0) continue;
      const Peer &p = g_peers[n - 1];
      const uint32_t frames = p.frames;
      const uint32_t missing = p.missing;
      const uint32_t d_frames = frames - s_frames[n - 1];
      sum_frames += d_frames;
      sum_missing += missing - s_missing[n - 1];
      s_frames[n - 1] = frames;
      s_missing[n - 1] = missing;
      note_printf("# peer node=%u boot=%lu seq=%lu rate_hz=%.1f frames=%lu csi=%lu missing=%lu "
                  "restarts=%lu rssi_dbm=%d tx_power_dbm=%.2f temp_c=%d alive=%u\n",
                  n, (unsigned long)p.boot, (unsigned long)p.seq, d_frames * per_sec,
                  (unsigned long)frames, (unsigned long)(p.csi - p.ctrl_csi), (unsigned long)missing,
                  (unsigned long)p.restarts, p.rssi_dbm, p.tx_qdbm / QDBM_PER_DBM, p.temp_c,
                  peer_alive(n, PEER_LOST_MS) ? 1u : 0u);
    }
    if (sum_frames + sum_missing > 0) loss_pct = 100.0f * sum_missing / (sum_frames + sum_missing);
  }
  adjust_step(dropped - s_dropped);
  post_lcd(send_hz, recv_hz, loss_pct);
  s_matched = matched;
  s_dropped = dropped;
  s_seq = seq;
}

void loop() {
  static uint32_t s_report_ms = millis();
  static uint32_t s_hello_ms = 0;
  delay(LOOP_DELAY_MS);
  poll_commands();
  handle_ctrl();
  save_channel_if_complete();
  check_watchdog();
  save_seen_if_changed();
  const csi_buttons::Action action = g_buttons.poll();
  if (action == csi_buttons::Action::BRIGHTNESS || action == csi_buttons::Action::WAKE) {
    note_printf("# lcd brightness=%u source=button\n", csi_lcd_brightness());
  }
  const uint32_t now = millis();
  if (now - s_hello_ms >= HELLO_INTERVAL_MS) {
    s_hello_ms = now;
    send_ctrl(CTRL_HELLO, g_channel, 0);
  }
  if (now - s_report_ms >= REPORT_INTERVAL_MS) {
    report(now - s_report_ms);
    s_report_ms = now;
  }
}
