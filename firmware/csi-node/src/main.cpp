// CSI の送受を兼ねる機（csi-node・docs/decisions/0010 の段階 3-3 まで）。
//
// 全機が同じファームで、100 Hz の CSI 用の電波を出しながら、グループの他の機の電波を受けて CSI をシリアルに
// 1 行ずつ出す。ルーター・親機は使わない（ESP-NOW のブロードキャスト・固定チャンネル・固定レート）。
//
// - グループ: 番号・機番号・MAC の一覧・鍵を NVS に置く（GROUPSET。firmware/shared/CsiGroup）。
//   未登録・NVS の異常では電波を出さず、無線の命令も受け付けない
// - 記録（SD。node_rec.h）の開始・停止・印は、どの 1 台で操作しても全機に効く。記録の状態（番号 epoch・
//   セッション番号 sid・記録中か）を 1 秒ごとの合図に載せ、各機は新しい方を採る。聞き逃しても次の合図で追いつく
// - 日時（node_time.h）は 1 台が知れば、合図で全機に伝わる
// - 全機共通の時計（CsiClockCore.h）を電波だけで合わせ、10 ms ごとの一巡に番号（round）を付ける。
//   各機は一巡に 1 発、機ごとに決まった時刻に送る
// - CSI の行の形は受信機（firmware/csi-rx）の format=3 に、送った機の起動回数と round を足した format=4。
//   <tx> で送った機を見分ける
// - CSI コールバックは Wi-Fi タスクで走るので、キューに積んで別のタスクで書き出す。あふれたら数える（dropped）
// - 保存の省き方（STEP）: 送る側は 100 Hz のまま、受ける側が一巡の番号で決めて 1・1/2・1/4・1/8 を残す。
//   文字にする前に省く（重いのは書き出し）。省いた数は skipped に数える
// - 制御パケット（1 秒ごとの合図・チャンネルの変更）は、グループの鍵で署名する（firmware/shared/CsiAuth）。
//   流し直しは「送り元の起動回数＋通し番号」が覚えている値以下なら捨てる（ctrl_replay）
// - チャンネルの変更は、全機が了解したときだけ行う（1 台でも欠けたら変えない）
//
// シリアルの命令（921600 bps。応答は # 行）:
//   WHO                役割・MAC・グループ・機番号・起動回数・版
//   HEAD               起動時の見出しをもう一度出す（再起動させずに始めた記録に、機の一覧を残すため）
//   MSTAT              他の機が見えているか（機ごとに # mstat の行、最後に # ack cmd=MSTAT）
//   CH <1-13>          全機のチャンネルを変える（全機が揃えば NVS に残る）
//   ROLE TX|RX|BOTH    CSI 用の電波を出すか・CSI を出力するか（NVS に残る）
//   STEP AUTO|1|2|4|8  保存を省く段（再起動で AUTO）
//   SLOT ON|OFF        一巡の決まった時刻に送るか（再起動で ON。OFF は送り始めを乱数でずらし、自分の 10 ms ごと）
//   TXP <2-20>         この機の送信出力の上限 [dBm]（再起動で既定に戻る）
//   GROUPSET … / GROUPCLEAR   グループの登録・削除（再起動する）
//   ROSTER <版> <機番号=MAC,…>  新しい一覧を電波で全機に配り、反映する（再起動する）
//   MSTART / MSTOP     全機の SD の記録を始める / 止める（ボタン A / B と同じ）
//   MMARK [ラベル]     全機の記録に印を付ける（ボタン C と同じ） / MCANCEL <印の番号>  印の取り消しを足す
//   TIME <日時> <UTC からの差 秒> / WIFISET … / WIFICLEAR   日時・NTP の Wi-Fi（node_time.h）
//   SDLS・SDGET・SDRM・SDINFO・SDROTATE・SDEVENTS・SDFMT PACK|CSV   この機の SD（node_rec.h）
//   REBOOT / WDTTEST   再起動 / ウォッチドッグの試験
//   試験用のビルドだけ（CSI_NODE_TEST=1）: RATE <Hz>・REPLAY・FORGE・MUTE <秒>・LATE <ms>・REPLAYSTOP <秒>・SDFAULT <回数>・
//   SLOT SAME（全機が同じ時刻に送る。わざとぶつける）・SDSTEP <1|2|4|8>（SD の段だけを変える）
//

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
#include <CsiClockCore.h>
#include <CsiGroup.h>
#include <CsiLcd.h>
#include <CsiLcdText.h>
#include <CsiPower.h>
#include <CsiRecordCore.h>

#include "node_log.h"
#include "node_rec.h"
#include "node_time.h"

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
constexpr uint32_t SD_ROWS_MAX = 400;          // SD で取りこぼさない行数 [行/秒]（段階 0 の実測 491 に余裕を取った値）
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

// 記録の共有
constexpr uint32_t START_DELAY_MS = 1000;     // 開始を予告してから始めるまで [ms]（全機がファイルを開き終える時間）
constexpr uint32_t STATE_BURST = 5;           // 状態が変わったとき、合図を続けて送る回数
constexpr uint32_t CLOSE_WAIT_MS = 3000;      // 停止の後、伝票と受領を書くためにファイルを閉じずに待つ時間 [ms]
constexpr uint32_t RECEIPT_WAIT_MS = 2500;    // 開始・停止から、各機の受領をまとめるまで [ms]（CLOSE_WAIT_MS より短く）
constexpr uint32_t JOIN_WAIT_MS = 3500;       // 起動の後、記録を再開する前に仲間の合図を待つ上限 [ms]
constexpr uint32_t WINDOW_IDLE_MS = 2000;     // 途絶えた機の受信の一覧を書き出すまで [ms]
constexpr uint32_t LEDGER_COPY_MS = 5000;     // 他の機の帳簿の控えを書く間隔 [ms]（累計なので、間が空いても失わない）
constexpr uint32_t LEDGER_CLOSE_MS = 500;     // 停止の後の間隔 [ms]（閉じる前に、最後の控えを残す）
constexpr uint32_t MARK_ATTEMPTS = 5;         // 印を送る回数の上限
constexpr uint32_t MARK_RETRY_MS = 150;       // その間隔 [ms]
constexpr size_t MARK_LABEL_LEN = 24;         // 印のラベルの上限 [byte]
constexpr const char *MARK_DEFAULT_LABEL = "button";

constexpr float TX_POWER_MIN_DBM = 2.0f;
constexpr float TX_POWER_MAX_DBM = 20.0f;
constexpr float QDBM_PER_DBM = 4.0f;  // esp_wifi の出力の単位は 0.25 dBm

constexpr uint8_t BROADCAST_ADDR[ESP_NOW_ETH_ALEN] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};

// ---- 電波の形（リトルエンディアン） --------------------------------------------

// CSI 用の電波。1 対 1 のファーム（"CSIT"）とは識別子が違い、互いに無視する。署名は付けない
// （中身は計測の番号だけ。命令には使わない）
constexpr uint32_t DATA_MAGIC = 0x4E495343;  // "CSIN"
constexpr uint16_t DATA_VERSION = 3;
struct __attribute__((packed)) DataPacket {
  uint32_t magic;
  uint16_t version;
  uint16_t gid;     // グループ番号
  uint8_t node;     // 機番号
  int8_t tx_qdbm;   // 送信出力の上限 [0.25 dBm]
  int8_t temp_c;    // チップの温度 [℃]（内蔵センサーの目安）
  uint8_t hop;      // 基準の機から何台目か（0 = 基準の機）
  uint32_t boot;    // 起動回数
  uint32_t seq;     // 連番（起動で 0 に戻る。送れなくても進める）
  uint32_t round;   // 一巡の番号（clock の時計で、10 ms ごとに 1 進む）
  uint32_t clock;   // 共通の時計の番号
  uint32_t prev_seq;  // 送り終えたことを確かめた、前の 1 発
  int64_t prev_us;  // それを送り終えた時刻 [us]（共通の時計。-1 = 無い）
};

constexpr uint32_t CTRL_MAGIC = 0x47495343;  // "CSIG"
constexpr uint16_t CTRL_VERSION = 8;         // 版 7（段階 3-3）より前・1 対 1 の版 2 とは形が違い、互いに無視する
enum CtrlCmd : uint8_t {
  CTRL_HELLO = 1,      // 合図（arg = 今のチャンネル、ref = 使っている一覧の版 | 反映待ちの版 << 16）
  CTRL_CH_PREP = 2,    // 予告: このチャンネルに移れるか（arg = チャンネル、ref = 予告の番号）
  CTRL_CH_ACK = 3,     // 了解（arg = 予告した機番号、ref = 予告の番号）
  CTRL_CH_COMMIT = 4,  // 実行（ref = 予告の番号）
  CTRL_CH_ABORT = 5,   // 取りやめ（ref = 予告の番号）
  CTRL_MARK = 6,       // 印（body = MarkBody。初めて受けた機は 1 回だけ中継する）
  CTRL_MARK_ACK = 7,   // 印の受領（arg = 印を付けた機番号、body = MarkBody）
  CTRL_ROSTER = 8,     // 機番号と MAC の一覧（arg = 一覧の版、body = RosterBody）。登録の無い機からも受ける
};
constexpr size_t BODY_LEN = 136;  // [byte]
// 帳簿: 送り元が送った数・受けた数・書いた行数の累計（ADR 0010 の 7）。聞いた機が控えとして自分の記録に書く
struct __attribute__((packed)) Ledger {
  uint32_t tx_seq;     // 次に送る連番（起動から）
  uint32_t tx_fail;    // 送れなかった数（起動から）
  uint32_t rows;       // SD に渡した CSI の行（今の記録）
  uint32_t rows_lost;  // SD のバッファがあふれて失った行（今の記録）
  uint32_t skipped;    // 段の決まりで省いた数（起動から）
  uint32_t dropped;    // キューがあふれて失った数（起動から）
  uint32_t heard[MAX_NODES];  // 機ごとの、受けた CSI 用の電波の数（起動から）
};
// 印以外の制御パケットが載せる、送り元の記録の状態と日時
struct __attribute__((packed)) StateBody {
  uint32_t epoch;
  uint32_t sid;
  uint8_t rec;
  uint8_t by;
  uint16_t start_in_ms;  // 記録を始めるまでの残り [ms]（0 = もう始まっている）
  uint8_t sd;            // node_rec::Sd
  uint8_t time_src;      // 0 = 日時を知らない、1 = 他の機から聞いた、2 = 自分で知った（TIME・NTP）
  int16_t tz_min;
  int64_t unix_ms;
  int64_t mesh_us;   // 共通の時計の今の時刻 [us]
  int64_t start_us;  // 記録を始める時刻 [us]（共通の時計。-1 = 決まっていない）
  uint32_t clock;    // 共通の時計の番号（0 = まだ無い）
  uint8_t hop;
  uint8_t clock_ref;      // 時計の基準の機の番号（255 = 知らない）
  uint8_t clock_ref_age;  // その消息の古さ [0.1 秒]
  uint8_t roster_digest;  // 使っている一覧の要約
  Ledger ledger;
};
static_assert(sizeof(StateBody) == BODY_LEN, "StateBody");
enum MarkKind : uint8_t { MARK_NOTE = 1, MARK_CANCEL = 2 };
struct __attribute__((packed)) MarkBody {
  uint32_t sid;
  uint32_t boot;    // 印を付けた機の起動回数
  uint32_t n;       // その機の、起動してから何個目か（1〜）
  uint8_t node;     // 印を付けた機番号
  uint8_t kind;     // MarkKind
  uint16_t age_ms;  // ボタンを押してから、このパケットを送るまで [ms]
  char label[MARK_LABEL_LEN];  // 取り消しなら、取り消す印の番号
  uint8_t reserved[BODY_LEN - 16 - MARK_LABEL_LEN];  // 0 を入れる
};
static_assert(sizeof(MarkBody) == BODY_LEN, "MarkBody");
struct __attribute__((packed)) RosterBody {
  uint8_t macs[MAX_NODES][csi_group::MAC_LEN];  // 機番号 - 1 の位置（全部 0 = いない）
  uint8_t reserved[BODY_LEN - MAX_NODES * csi_group::MAC_LEN];  // 0 を入れる
};
static_assert(sizeof(RosterBody) == BODY_LEN, "RosterBody");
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
  uint8_t body[BODY_LEN];
  uint8_t tag[csi_auth::TAG_LEN];
};
constexpr size_t CTRL_SIGNED_LEN = offsetof(CtrlPacket, tag);
static_assert(sizeof(CtrlPacket) <= ESP_NOW_MAX_DATA_LEN, "CtrlPacket");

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

static volatile bool g_radio_off = false;   // NTP のために無線を止めている間は送らない
#if CSI_NODE_TEST
static volatile bool g_muted = false;       // 試験用: 電波の届かない所へ移ったふりをする（送らない・聞かない）
#else
constexpr bool g_muted = false;
#endif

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

static volatile uint8_t g_step = 1;     // USB に出す行を省く段
static bool g_step_auto = true;
static volatile uint8_t g_sd_step = 1;  // SD に残す行を省く段
static volatile uint32_t g_sd_skipped = 0;  // SD の段の決まりで省いた数

// 受信の一覧（Wi-Fi タスクが足し、loop が書き出す）と、送信の一覧（送信タスクが足す。送れた連番だけ）
struct WindowEvent {
  uint8_t node;  // 自分の機番号なら送信の一覧
  csi_rec::RxWindow w;
};
static csi_rec::RxWindow g_windows[MAX_NODES];     // g_seq_mux で守る。自分の番号の所は送信の一覧
static volatile uint32_t g_heard_n[MAX_NODES] = {};  // 機ごとの、一覧に足した数（起動から）
static volatile uint32_t g_window_ms[MAX_NODES] = {};
constexpr UBaseType_t WINDOW_QUEUE_DEPTH = 32;
static QueueHandle_t g_window_queue = nullptr;
static volatile uint32_t g_window_lost = 0;        // 書き出しが追いつかず捨てた一覧の数

// 制御パケット（受信コールバック → loop）
struct CtrlEvent {
  uint8_t node;
  uint8_t cmd;
  uint16_t arg;
  uint32_t ref;
  uint32_t boot;   // 送り元の起動回数
  uint32_t rx_ms;  // 受けた時刻 [ms]
  int64_t rx_us;   // 同 [us]（esp_timer）
  uint8_t body[BODY_LEN];
};
constexpr UBaseType_t CTRL_QUEUE_DEPTH = 32;
static QueueHandle_t g_ctrl_queue = nullptr;
static csi_group::Last g_last[MAX_NODES];     // 受信コールバックだけが読み書きする
static volatile uint32_t g_seen_boot[MAX_NODES] = {};  // 署名を確かめた起動回数（loop が NVS に写す）
static volatile uint16_t g_roster_heard = 0;     // 最後に電波で聞いた一覧の版と、その時刻 [ms]
static volatile uint32_t g_roster_heard_ms = 0;
static volatile bool g_roster_asked = false;     // 古い一覧の機が、新しい一覧を求めている
// チャンネルの変更（自分が始めたとき）
static volatile uint32_t g_ack_ref = 0;       // 待っている予告の番号（0 = 待っていない）
static volatile uint16_t g_ack_mask = 0;      // 了解した機
static volatile uint16_t g_here_mask = 0;     // 今のチャンネルで合図を聞いた機

// ---- 全機共通の時計（決まりは CsiClockCore.h） -------------------------------------
// この機の時刻は esp_timer [us]。CSI の行の受信時刻（rx_us）は別の数え方だが、同じ水晶なので差は一定。

constexpr int64_t TX_BIAS_US = -105;        // 送り終えの検知 − 受けた側の受信の検知 [us]（実測。test-log の 2026-12-29）
constexpr uint32_t TX_PENDING = 16;         // 送り終えを待つ電波の数の上限
constexpr int64_t TX_LATE_US = 50000;       // 送ってからこれより遅い検知は使わない [us]
constexpr uint32_t RX_KEEP = 4;             // 機ごとに覚えておく、最近受けた電波の数
static portMUX_TYPE g_clock_mux = portMUX_INITIALIZER_UNLOCKED;  // 下のすべてを守る
static csi_clock::MeshClock g_clock;
static csi_clock::TimestampOffset g_ts;      // esp_timer の下の 32 bit − rx_us
struct TxPending {
  int64_t at;    // 送るよう頼んだ時刻 [us]
  uint32_t seq;
  bool data;     // CSI 用の電波
};
static TxPending g_tx_pending[TX_PENDING];
static uint32_t g_tx_head = 0;              // 次に入れる所
static uint32_t g_tx_tail = 0;              // 次に送り終える所
static bool g_tx_done_ok = false;
static uint32_t g_tx_done_seq = 0;
static int64_t g_tx_done_us = 0;            // 送り終えた時刻 [us]（esp_timer）
static SemaphoreHandle_t g_send_lock = nullptr;  // 送る順と、待ちの並びを揃える
struct RxKeep {
  uint32_t boot;
  uint32_t seq;
  int64_t at;    // 受けた時刻 [us]（esp_timer）
};
static RxKeep g_rx_keep[MAX_NODES][RX_KEEP] = {};
static uint32_t g_rx_count[MAX_NODES] = {};

static int64_t mesh_now(bool *ready) {
  const int64_t now = esp_timer_get_time();
  portENTER_CRITICAL(&g_clock_mux);
  *ready = g_clock.ready();
  const int64_t t = g_clock.mesh(now);
  portEXIT_CRITICAL(&g_clock_mux);
  return t;
}

// 受けた電波の受信時刻（rx_us）を esp_timer の時刻に直す（Wi-Fi タスク）
static int64_t local_of(uint32_t rx_us) {
  const int64_t now = esp_timer_get_time();
  const uint32_t d = static_cast<uint32_t>(now) - rx_us;  // 時計の差 + コールバックまでの遅れ
  portENTER_CRITICAL(&g_clock_mux);
  const uint32_t late = g_ts.add(d);
  portEXIT_CRITICAL(&g_clock_mux);
  return now - late;
}

// 相手の電波に載っていた「前の 1 発を送り終えた時刻」と、それを受けた時刻を比べる（Wi-Fi タスク）
// 同じ時計で動いている機なら true（一巡の番号を比べてよい）
static bool clock_sample(uint8_t node, const DataPacket &d, uint32_t rx_us) {
  const int64_t at = local_of(rx_us);
  portENTER_CRITICAL(&g_clock_mux);
  RxKeep *keep = g_rx_keep[node - 1];
  if (d.prev_us >= 0) {
    for (uint32_t i = 0; i < RX_KEEP; i++) {
      if (keep[i].at != 0 && keep[i].boot == d.boot && keep[i].seq == d.prev_seq) {
        g_clock.sample(node, d.clock, d.hop, d.prev_us - TX_BIAS_US, keep[i].at);
        break;
      }
    }
  }
  keep[g_rx_count[node - 1]++ % RX_KEEP] = {d.boot, d.seq, at};
  const bool same = d.clock != 0 && d.clock == g_clock.clock();
  portEXIT_CRITICAL(&g_clock_mux);
  return same;
}

// ESP-NOW で送る。送り終えの知らせ（on_sent）には中身が無いので、送った順に並べて対応づける
static esp_err_t radio_send(const void *data, size_t len, bool is_data, uint32_t seq) {
  xSemaphoreTake(g_send_lock, portMAX_DELAY);
  const int64_t now = esp_timer_get_time();
  portENTER_CRITICAL(&g_clock_mux);
  if (g_tx_head - g_tx_tail >= TX_PENDING ||
      (g_tx_head != g_tx_tail && now - g_tx_pending[g_tx_tail % TX_PENDING].at > 10 * TX_LATE_US)) {
    g_tx_tail = g_tx_head;  // 知らせが来なかった分がある。対応がずれないように捨てる
  }
  g_tx_pending[g_tx_head++ % TX_PENDING] = {now, seq, is_data};
  portEXIT_CRITICAL(&g_clock_mux);
  const esp_err_t err = esp_now_send(BROADCAST_ADDR, static_cast<const uint8_t *>(data), len);
  if (err != ESP_OK) {
    portENTER_CRITICAL(&g_clock_mux);
    if (g_tx_head != g_tx_tail) g_tx_head--;
    portEXIT_CRITICAL(&g_clock_mux);
  }
  xSemaphoreGive(g_send_lock);
  return err;
}

// ---- 出力（1 行 1 回の書き込み。書き出しタスクの行と混ざらないように） --------------------

volatile bool g_serial_paused = false;

void note_printf(const char *fmt, ...) {
  char buf[LOG_LINE_MAX];
  va_list ap;
  va_start(ap, fmt);
  const int n = vsnprintf(buf, sizeof(buf), fmt, ap);
  va_end(ap);
  if (n <= 0) return;
  size_t len = static_cast<size_t>(n);
  if (len >= sizeof(buf)) {  // 長すぎる行は切る（改行は残す）
    len = sizeof(buf) - 1;
    buf[len - 1] = '\n';
  }
  if (!g_serial_paused) Serial.write(reinterpret_cast<const uint8_t *>(buf), len);
  node_rec::text(buf, len);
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
  uint32_t boot;  // 送った機の起動回数
  uint32_t round;  // 一巡の番号
  uint8_t node;
  bool ctrl;  // 制御パケット（連番は無い）
  bool round_ok;  // 同じ時計の番号
};
static SeqEntry g_seq_ring[SEQ_RING_SIZE];
static uint32_t g_seq_count = 0;
static uint32_t g_last_rx_us = 0;  // 最後に受けた電波の受信時刻 [us] と、そのときの millis（印の時刻を直すため）
static uint32_t g_last_rx_ms = 0;
static portMUX_TYPE g_seq_mux = portMUX_INITIALIZER_UNLOCKED;

static void remember_seq(const SeqEntry &e) {
  const uint32_t now = millis();
  portENTER_CRITICAL(&g_seq_mux);
  g_seq_ring[g_seq_count % SEQ_RING_SIZE] = e;
  g_seq_count++;
  g_last_rx_us = e.rx_us;
  g_last_rx_ms = now;
  portEXIT_CRITICAL(&g_seq_mux);
}

// millis の時刻 at_ms を、CSI の行と同じ受信時刻 [us] に直す（まだ何も受けていなければ false）
static bool rx_us_at(uint32_t at_ms, uint32_t *rx_us) {
  portENTER_CRITICAL(&g_seq_mux);
  const uint32_t us = g_last_rx_us;
  const uint32_t ms = g_last_rx_ms;
  const bool have = g_seq_count > 0;
  portEXIT_CRITICAL(&g_seq_mux);
  *rx_us = us + static_cast<uint32_t>(static_cast<int32_t>(at_ms - ms) * 1000);
  return have;
}

// 一覧に足す（受信は Wi-Fi タスク、送信は送信タスク）。区切りをまたいだ分は loop に渡す
static void add_window(uint8_t node, uint32_t boot, uint32_t seq) {
  WindowEvent ev;
  ev.node = node;
  portENTER_CRITICAL(&g_seq_mux);
  const bool full = csi_rec::window_add(g_windows[node - 1], boot, seq, &ev.w);
  portEXIT_CRITICAL(&g_seq_mux);
  g_window_ms[node - 1] = millis();
  g_heard_n[node - 1]++;
  if (full && xQueueSend(g_window_queue, &ev, 0) != pdTRUE) g_window_lost++;
}

static bool find_seq(uint32_t rx_us, uint8_t node, SeqEntry *out) {
  bool found = false;
  portENTER_CRITICAL(&g_seq_mux);
  const uint32_t n = g_seq_count < SEQ_RING_SIZE ? g_seq_count : SEQ_RING_SIZE;
  for (uint32_t i = 0; i < n; i++) {
    const SeqEntry &e = g_seq_ring[(g_seq_count - 1 - i) % SEQ_RING_SIZE];
    if (e.rx_us == rx_us && e.node == node) {
      *out = e;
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
  if (buf == nullptr || type != WIFI_PKT_MGMT || !g_group.ok || g_muted) return;
  const auto *pkt = static_cast<const wifi_promiscuous_pkt_t *>(buf);
  const uint8_t *f = pkt->payload;
  const size_t len = pkt->rx_ctrl.sig_len;
  if (len < FRAME_ADDR2 + csi_group::MAC_LEN) return;
  const uint8_t node = csi_group::node_of(g_group.cfg, f + FRAME_ADDR2);
  if (node == 0 || node == g_group.cfg.node) return;
  uint32_t magic = 0;
  if (len >= FRAME_BODY + sizeof(magic)) memcpy(&magic, f + FRAME_BODY, sizeof(magic));
  if (magic == CTRL_MAGIC) {  // 中身は on_espnow_recv が読む。ここでは CSI を行にしない印だけを残す
    remember_seq({pkt->rx_ctrl.timestamp, 0, 0, 0, node, true, false});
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
    if ((g_group.role & csi_group::ROLE_RX) != 0) add_window(node, d.boot, d.seq);
  }
  const bool same_clock = clock_sample(node, d, pkt->rx_ctrl.timestamp);
  remember_seq({pkt->rx_ctrl.timestamp, d.seq, d.boot, d.round, node, false, same_clock});
}

// 一覧の配布。足されたばかりの機はこちらの一覧に無いので、送り元の MAC では断らない。
// 確かめるのは署名と版（版は増えるだけなので、流し直しは「古い版」として捨てられる）
static void on_roster(const CtrlPacket &c) {
  if (c.version != CTRL_VERSION || c.gid != g_group.cfg.gid || c.node < 1 || c.node > MAX_NODES ||
      !csi_auth::verify(g_group.key, reinterpret_cast<const uint8_t *>(&c), CTRL_SIGNED_LEN, c.tag)) {
    g_ctrl_bad++;
    return;
  }
  if (c.arg < g_group.cfg.roster) {  // 採らない。送り元が古いままなら、新しい一覧を送り返す（送る間隔は限る）
    g_ctrl_replay++;
    g_roster_asked = true;
    return;
  }
  g_ctrl_ok++;
  g_roster_heard = c.arg;
  g_roster_heard_ms = millis();
  if (c.arg == g_group.cfg.roster) return;
  CtrlEvent ev = {c.node, c.cmd, c.arg, c.ref, c.boot, millis(), esp_timer_get_time(), {}};
  memcpy(ev.body, c.body, sizeof(ev.body));
  xQueueSend(g_ctrl_queue, &ev, 0);
}

// 制御パケット: 一覧 → 版・グループ → 署名 → 流し直し の順に確かめ、通ったものだけを loop に渡す
static void on_espnow_recv(const uint8_t *mac, const uint8_t *data, int len) {
  if (mac == nullptr || data == nullptr || len < static_cast<int>(sizeof(uint32_t))) return;
  uint32_t magic = 0;
  memcpy(&magic, data, sizeof(magic));
  if (magic != CTRL_MAGIC || !g_group.ok || g_muted) return;
  CtrlPacket c = {};
  const bool whole = len == static_cast<int>(sizeof(c));
  if (whole) memcpy(&c, data, sizeof(c));
  if (whole && c.cmd == CTRL_ROSTER) {
    on_roster(c);
    return;
  }
  const uint8_t node = csi_group::node_of(g_group.cfg, mac);
  if (node == 0 || node == g_group.cfg.node) {
    g_ctrl_unknown++;
    return;
  }
  if (!whole) {
    g_ctrl_bad++;
    return;
  }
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
  if (c.cmd == CTRL_HELLO && c.arg == g_channel) g_here_mask |= node_bit(node);
  if (c.cmd == CTRL_CH_ACK) {
    if (g_ack_ref != 0 && c.arg == g_group.cfg.node && c.ref == g_ack_ref) g_ack_mask |= node_bit(node);
    return;
  }
  CtrlEvent ev = {node, c.cmd, c.arg, c.ref, c.boot, millis(), esp_timer_get_time(), {}};
  memcpy(ev.body, c.body, sizeof(ev.body));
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
  if (info == nullptr || info->buf == nullptr || g_muted) return;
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
  const int64_t now = esp_timer_get_time();
  portENTER_CRITICAL(&g_clock_mux);
  if (g_tx_tail != g_tx_head) {
    const TxPending p = g_tx_pending[g_tx_tail++ % TX_PENDING];
    if (p.data && status == ESP_NOW_SEND_SUCCESS && now - p.at < TX_LATE_US) {
      g_tx_done_ok = true;
      g_tx_done_seq = p.seq;
      g_tx_done_us = now;
    }
  }
  portEXIT_CRITICAL(&g_clock_mux);
  if (status == ESP_NOW_SEND_SUCCESS) {
    g_cb_ok++;
  } else {
    g_cb_fail++;
  }
}

// ---- 書き出しタスク ----------------------------------------------------------
// 1 行の形は format=4 = firmware/csi-rx の format=3 に、送った機の起動回数と一巡の番号を足したもの（README の「出力」）。

constexpr uint16_t FORMAT_VERSION = 4;
constexpr uint32_t WRITER_STACK = 4096;  // [byte]
constexpr UBaseType_t WRITER_PRIORITY = 1;

// CSI の 1 行を文字にする。長さを返す
static size_t format_row(char *line, size_t size, const CsiRecord &rec, bool matched, const SeqEntry &e) {
  static const char HEX_DIGITS[] = "0123456789abcdef";
  const uint8_t *m = g_group.cfg.macs[rec.node - 1];
  int pos = snprintf(line, size,
                     "CSI,%lu,%02x%02x%02x%02x%02x%02x,%lld,%lld,%lld,%d,%d,%u,%u,%u,%u,%u,%u,%u,%u,htltf,%u,",
                     (unsigned long)rec.rx_us, m[0], m[1], m[2], m[3], m[4], m[5],
                     matched ? static_cast<long long>(e.seq) : -1LL,
                     matched ? static_cast<long long>(e.boot) : -1LL,
                     matched && e.round_ok ? static_cast<long long>(e.round) : -1LL, rec.rssi_dbm, rec.noise_floor_dbm,
                     rec.channel, rec.secondary, rec.sig_mode, rec.mcs, rec.cwb, rec.stbc, rec.sgi,
                     rec.first_word_invalid, LTF_BYTES);
  for (uint16_t i = 0; i < LTF_BYTES; i++) {
    const uint8_t b = static_cast<uint8_t>(rec.buf[i]);
    line[pos++] = HEX_DIGITS[b >> 4];
    line[pos++] = HEX_DIGITS[b & 0x0F];
  }
  const uint32_t crc = crc32_ieee(reinterpret_cast<const uint8_t *>(line), pos);
  pos += snprintf(line + pos, size - pos, "*%08lx\n", (unsigned long)crc);
  return static_cast<size_t>(pos);
}

static void pack_row(const CsiRecord &rec, bool matched, const SeqEntry &e) {
  static_assert(csi_rec::ROW_CSI_BYTES == LTF_BYTES, "ROW_CSI_BYTES");
  csi_rec::Row row = {};
  row.tx = rec.node;
  row.rssi_dbm = rec.rssi_dbm;
  row.noise_floor_dbm = rec.noise_floor_dbm;
  row.flags = (rec.first_word_invalid ? csi_rec::FLAG_FIRST_WORD_INVALID : 0) |
              (matched ? csi_rec::FLAG_SEQ_KNOWN : 0) |
              (matched && e.round_ok ? csi_rec::FLAG_ROUND_KNOWN : 0);
  row.rx_us = rec.rx_us;
  row.tx_boot = matched ? e.boot : 0;
  row.seq = matched ? e.seq : 0;
  row.round = matched && e.round_ok ? e.round : 0;
  memcpy(row.csi, rec.buf, sizeof(row.csi));
  const csi_rec::Radio radio = {rec.channel, rec.secondary, rec.sig_mode, rec.mcs,
                                rec.cwb,     rec.stbc,      rec.sgi};
  node_rec::row(row, radio);
}

static void writer_task(void *arg) {
  (void)arg;
  static char line[128 + 2 * LTF_BYTES + 16];
  CsiRecord rec;
  for (;;) {
    if (xQueueReceive(g_queue, &rec, portMAX_DELAY) != pdTRUE) continue;
    SeqEntry e = {};
    bool matched = find_seq(rec.rx_us, rec.node, &e);
    for (uint32_t r = 0; !matched && r < SEQ_WAIT_RETRIES; r++) {
      vTaskDelay(1);
      matched = find_seq(rec.rx_us, rec.node, &e);
    }
    if (matched && e.ctrl) {
      g_ctrl_csi++;
      g_peers[rec.node - 1].ctrl_csi++;
      continue;
    }
    if (!matched) g_seq_unmatched++;
    // 文字にする前に省く。一巡の番号で決めるので、残した一巡には全経路が揃う（時計が違う機の行だけ、連番で決める）。
    // 番号が分からない行は、省く間は残す番か決められないので出さない
    const uint32_t turn = e.round_ok ? e.round : e.seq;
    const uint8_t usb_step = g_step;
    const uint8_t sd_step = g_sd_step;
    const bool to_usb = usb_step == 1 || (matched && csi_group::keep(turn, usb_step));
    const bool sd_on = node_rec::rows_on();
    const bool to_sd = sd_on && (sd_step == 1 || (matched && csi_group::keep(turn, sd_step)));
    if (!to_usb) g_skipped++;
    if (sd_on && !to_sd) g_sd_skipped++;
    const bool sd_text = to_sd && !node_rec::packed();
    size_t len = 0;
    if (to_usb || sd_text) len = format_row(line, sizeof(line), rec, matched, e);
    // SD を先にする（シリアルの書き出しは待つことがある）
    if (sd_text) node_rec::line(line, len);
    if (to_sd && !sd_text) pack_row(rec, matched, e);
    if (to_usb) {
      if (!g_serial_paused) Serial.write(reinterpret_cast<const uint8_t *>(line), len);
      g_written++;
    }
  }
}

// ---- 送信タスク --------------------------------------------------------------
// loop はシリアルの書き出しや命令で待つことがあるので、送信は別のタスクで間隔を守る。

constexpr uint32_t SENDER_STACK = 3072;  // [byte]
constexpr UBaseType_t SENDER_PRIORITY = 5;
constexpr BaseType_t SENDER_CORE = 1;    // Wi-Fi のタスクはコア 0

// 送り方:
// - 順番（SLOT ON。既定）: 共通の時計の一巡（10 ms）ごとに、機ごとに決まった時刻に 1 発送る
// - 自由（SLOT OFF）: 自分の 10 ms ごとに送る（段階 3-1 までの送り方。比べるために残す）。
//   切り替えるたびに送り始めを乱数でずらす。ずらさないと、順番の時刻をほぼそのまま引き継ぎ
//   （機どうしの進み方の差は 100 万分の数）、比べても違いが出ない
// - 同時（SLOT SAME。試験用のビルドだけ）: 全機が一巡の同じ時刻に送る（わざとぶつける）

enum class SlotMode : uint8_t { OFF, ON, SAME };
static volatile SlotMode g_slot_mode = SlotMode::ON;
static volatile uint32_t g_free_shift_ms = 0;  // 自由に送り始める前に待つ時間 [ms]（0 = 済み）
static volatile uint32_t g_round_late = 0;   // 遅れて次の一巡に入ったので、送らずに飛ばした数
static TaskHandle_t g_sender = nullptr;
static esp_timer_handle_t g_slot_timer = nullptr;
constexpr int64_t SLOT_MIN_WAIT_US = 100;    // これより短い待ちは待たない [us]
constexpr uint32_t SLOT_WAIT_LIMIT_MS = 100; // タイマーの知らせが来ないときの上限 [ms]

static void on_slot(void *arg) {
  (void)arg;
  xTaskNotifyGive(g_sender);
}

static int64_t own_slot() {
  uint8_t rank = 0;
  for (uint8_t n = 1; n < g_group.cfg.node; n++) {
    if (!csi_group::is_zero_mac(g_group.cfg.macs[n - 1])) rank++;
  }
  return csi_clock::slot_offset(rank, g_group.cfg.count);
}

// 自分の番まで待つ。送ってよければ true と一巡の番号
static bool wait_slot(int64_t slot, uint32_t *round) {
  static uint32_t s_clock = 0;
  static int64_t s_last = -1;
  bool ready = false;
  const int64_t now = mesh_now(&ready);
  if (!ready) {
    vTaskDelay(1);
    return false;
  }
  const uint32_t clock = g_clock.clock();
  if (clock != s_clock) {  // 別の時計の番号とは比べられない
    s_clock = clock;
    s_last = -1;
  }
  int64_t r = csi_clock::next_round(now, slot, s_last);
  if (r * csi_clock::ROUND_US + slot - now > csi_clock::REWIND_US) r = csi_clock::next_round(now, slot, -1);
  s_last = r;
  const int64_t wait = r * csi_clock::ROUND_US + slot - now;
  if (wait > SLOT_MIN_WAIT_US) {
    esp_timer_stop(g_slot_timer);  // 動いていなければ失敗するが、かまわない
    ulTaskNotifyTake(pdTRUE, 0);
    if (esp_timer_start_once(g_slot_timer, wait) != ESP_OK) {
      vTaskDelay(1);
      return false;
    }
    ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(SLOT_WAIT_LIMIT_MS));
  }
  if (mesh_now(&ready) >= (r + 1) * csi_clock::ROUND_US) {
    g_round_late++;
    return false;
  }
  *round = static_cast<uint32_t>(r);
  return true;
}

static void sender_task(void *arg) {
  (void)arg;
  const int64_t slot = own_slot();
  TickType_t wake = xTaskGetTickCount();
  uint32_t carry_us = 0;
  for (;;) {
    uint32_t round = 0;
    const SlotMode mode = g_slot_mode;
    const bool by_slot = mode != SlotMode::OFF && g_send_interval_us == csi_clock::ROUND_US;
    if (by_slot) {
      const bool go = wait_slot(mode == SlotMode::SAME ? 0 : slot, &round);
      wake = xTaskGetTickCount();
      if (!go) continue;
    } else {
      if (g_free_shift_ms != 0) {
        vTaskDelay(pdMS_TO_TICKS(g_free_shift_ms));
        g_free_shift_ms = 0;
        wake = xTaskGetTickCount();
        carry_us = 0;
      }
      // 1 ms に満たない端数は次に繰り越し、平均の回数を合わせる
      carry_us += g_send_interval_us;
      vTaskDelayUntil(&wake, carry_us / US_PER_TICK);
      carry_us %= US_PER_TICK;
    }
    if ((g_group.role & csi_group::ROLE_TX) == 0 || g_radio_off || g_muted) continue;
    const uint32_t seq = g_seq;
    DataPacket d = {DATA_MAGIC, DATA_VERSION, g_group.cfg.gid, g_group.cfg.node, g_tx_qdbm,
                    g_temp_c, 0, g_group.boot, seq, round, 0, 0, -1};
    const int64_t now = esp_timer_get_time();
    portENTER_CRITICAL(&g_clock_mux);
    const bool ready = g_clock.ready();
    d.clock = g_clock.clock();
    d.hop = g_clock.shown_hop();
    if (!by_slot) d.round = static_cast<uint32_t>(g_clock.mesh(now) / csi_clock::ROUND_US);
    if (g_tx_done_ok) {
      d.prev_seq = g_tx_done_seq;
      d.prev_us = g_clock.mesh(g_tx_done_us);
    }
    portEXIT_CRITICAL(&g_clock_mux);
    if (!ready) continue;  // 起動してから共通の時計が決まるまで（最大約 2.5 秒）は送らない
    if (radio_send(&d, sizeof(d), true, seq) != ESP_OK) {
      g_send_err++;
    } else {
      add_window(g_group.cfg.node, g_group.boot, seq);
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

// 記録の状態（loop だけが読み書きする。電波で配り、NVS にも残す）
static csi_rec::RecState g_rec;
static int64_t g_start_mesh = -1;   // 記録を始める時刻 [us]（共通の時計。-1 = 分からない）
static uint32_t g_start_clock = 0;   // g_start_mesh を測った時計の番号（変わったら、その値は使えない）
static uint32_t g_start_at_ms = 0;  // 記録を始める時刻 [ms]（millis）
// 液晶の経過時間の起点 [ms]（esp_timer。負にもなる: 途中で再起動した機は、起動の前から数える）
static int64_t g_rec_from_ms = 0;
static bool g_rec_from_known = false;  // 起点がグループの開始の時刻か（false = この機が加わった時刻）
static uint32_t g_open_sid = 0;     // 今の記録（0 = 無し。SD が無くても入る）

// 起動時と SD のファイルの見出し。先頭の 2 行と # tx の行は csi-rx と同じ形（PC 側の読み取りをそのまま使うため）
static void print_header(Print &out) {
  char mac[13];
  char peer[13] = "000000000000";
  format_mac(mac, g_mac);
  const uint8_t first = first_peer();
  if (first != 0) format_mac(peer, g_group.cfg.macs[first - 1]);
  out.printf("# CSI receiver format=%u\n", FORMAT_VERSION);
  out.printf("# mac=%s channel=%u tx_mac=%s baud=%lu country=%s role=node tx_power_dbm=%.2f fw=%s "
             "reset=%s test=%d\n",
             mac, g_channel, peer, (unsigned long)SERIAL_BAUD, COUNTRY_CODE, tx_power_dbm(),
             CSI_FW_VERSION, csi_boot::reset_reason_name(), CSI_NODE_TEST);
  if (!g_group.ok) {
    out.printf("# not_grouped reason=%s (set with csikit flash --group)\n", g_group.reason);
    return;
  }
  out.printf("# group gid=%04x node=%u nodes=%u roster=%u boot=%lu boots=%lu do=%s step=%u\n",
             g_group.cfg.gid, g_group.cfg.node, g_group.cfg.count, g_group.cfg.roster,
             (unsigned long)g_group.boot, (unsigned long)(g_group.boot - g_group.boot0),
             csi_group::role_name(g_group.role), g_step);
  for (uint8_t n = 1; n <= MAX_NODES; n++) {
    if (n == g_group.cfg.node || csi_group::is_zero_mac(g_group.cfg.macs[n - 1])) continue;
    format_mac(peer, g_group.cfg.macs[n - 1]);
    out.printf("# tx id=%u mac=%s name=N%u%s\n", n, peer, n, n == first ? " primary=1" : "");
  }
  out.printf("# columns=CSI,rx_us,tx,seq,tx_boot,round,rssi_dbm,noise_floor_dbm,channel,secondary,sig_mode,"
             "mcs,cwb,stbc,sgi,first_word_invalid,ltf,len,hex*crc32\n");
}

static const char *slot_name() {
  const SlotMode mode = g_slot_mode;
  return mode == SlotMode::ON ? "on" : mode == SlotMode::OFF ? "off" : "same";
}

// どの記録の一部かを示す行（SD のファイルの見出しと、記録を始めるときのシリアル）
static void print_session(Print &out, const char *source) {
  char mac[13];
  format_mac(mac, g_mac);
  out.printf("# mesh session sid=%08lx gid=%04x node=%u mac=%s boot=%lu epoch=%lu started_by=%u "
             "source=%s uptime_ms=%lu usb_step=%u sd_step=%u slot=%s time_source=%s fw=%s\n",
             (unsigned long)g_rec.sid, g_group.cfg.gid, g_group.cfg.node, mac, (unsigned long)g_group.boot,
             (unsigned long)g_rec.epoch, g_rec.by, source, (unsigned long)millis(), g_step, g_sd_step,
             slot_name(), node_time::source_name(), CSI_FW_VERSION);
}

static void print_file_header(Print &out, const char *source, int32_t start_in_ms) {
  char iso[40];
  if (node_time::format_iso(iso, sizeof(iso), start_in_ms)) out.printf("# capture start=%s\n", iso);
  print_header(out);
  print_session(out, source);
  const csi_power::Status pw = csi_power::read();
  out.printf("# env temp_c=%d lcd_brightness=%u power_ok=%u charging=%u batt_pct=%d\n", g_temp_c,
             csi_lcd_brightness(), pw.ok ? 1u : 0u, pw.charging ? 1u : 0u, pw.ok ? pw.level_pct : -1);
}

static uint8_t default_step() {
  return csi_group::auto_step(g_group.cfg.count > 0 ? g_group.cfg.count - 1u : 0u, SEND_RATE_HZ,
                              USB_ROWS_MAX);
}

static uint8_t default_sd_step() {
  return csi_group::auto_step(g_group.cfg.count > 0 ? g_group.cfg.count - 1u : 0u, SEND_RATE_HZ,
                              SD_ROWS_MAX);
}

static csi_buttons::Buttons g_buttons;

// ---- 音（ボタンで付けた印が記録に残ったかを、画面を見なくても分かるように） ----------------

constexpr uint8_t SPEAKER_PIN = 25;
constexpr uint8_t SPEAKER_LEDC_CH = 0;     // 液晶のバックライトは 7 番（M5GFX）なので重ならない
constexpr uint8_t SPEAKER_DUTY_BITS = 10;  // duty の分解能 [bit]（ledcWriteTone と同じ）
constexpr uint32_t SPEAKER_DUTY = 128;     // 10 ビット（50% = 512）。1/8 で音量を下げる
constexpr uint32_t BEEP_MARK_HZ = 2000;    // 印を記録した [Hz]
constexpr uint32_t BEEP_MARK_MS = 120;     // [ms]
constexpr uint32_t BEEP_START_HZ = 2600;   // 記録を始めた [Hz]（高く短い）
constexpr uint32_t BEEP_START_MS = 120;    // [ms]
constexpr uint32_t BEEP_STOP_HZ = 1300;    // 記録を止めた [Hz]（印より低く、少し長い）
constexpr uint32_t BEEP_STOP_MS = 250;     // [ms]
constexpr uint32_t BEEP_NOT_REC_HZ = 500;  // 押したが効かなかった（印を残せない・始められない・止められない）[Hz]（低く長い）
constexpr uint32_t BEEP_NOT_REC_MS = 400;  // [ms]
static esp_timer_handle_t g_beep_timer = nullptr;  // 音を止める（SD のファイルを開く間は loop が待たされるので、loop では止めない）
constexpr uint32_t US_PER_MS = 1000;

static uint32_t g_mark_count = 0;            // この記録で書いた印の数
constexpr uint32_t MARK_FLASH_MS = 2000;     // 印を付けたことを画面に出す時間 [ms]
static uint32_t g_mark_flash_until_ms = 0;

static void speaker_init() {
  // 鳴らさない（GPIO25 を浮かせると雑音が出る）。先に分解能を決める: 決める前の ledcWrite(0) は、
  // ライブラリが「全部のビットが 1」と取り違えて duty を 1 にする。ESP.restart では前の音の高さが残り、小さく鳴り続けた
  ledcSetup(SPEAKER_LEDC_CH, BEEP_NOT_REC_HZ, SPEAKER_DUTY_BITS);
  ledcAttachPin(SPEAKER_PIN, SPEAKER_LEDC_CH);
  ledcWrite(SPEAKER_LEDC_CH, 0);
  esp_timer_create_args_t args = {};
  args.callback = [](void *) { ledcWriteTone(SPEAKER_LEDC_CH, 0); };
  args.name = "beep";
  if (esp_timer_create(&args, &g_beep_timer) != ESP_OK) g_beep_timer = nullptr;  // 音なしで続ける
}

static void speaker_beep(uint32_t freq_hz, uint32_t dur_ms) {
  if (g_beep_timer == nullptr) return;
  esp_timer_stop(g_beep_timer);  // 鳴っていなければ失敗するが、かまわない
  ledcWriteTone(SPEAKER_LEDC_CH, freq_hz);
  ledcWrite(SPEAKER_LEDC_CH, SPEAKER_DUTY);
  if (esp_timer_start_once(g_beep_timer, dur_ms * US_PER_MS) != ESP_OK) ledcWriteTone(SPEAKER_LEDC_CH, 0);
}

static void service_radio();  // SD のファイルの転送の間も、合図を送り制御を受ける
static void begin_join();     // 起動の後、記録を再開する前に仲間の合図を待つ

void setup() {
  Serial.setTxBufferSize(SERIAL_TX_BUFFER);
  Serial.setRxBufferSize(SERIAL_RX_BUFFER);
  Serial.begin(SERIAL_BAUD);
  delay(STARTUP_DELAY_MS);
  Serial.write('\n');  // 改行で終わらない ROM の起動ログと、次の行をつなげない

  g_queue = xQueueCreate(QUEUE_DEPTH, sizeof(CsiRecord));
  g_ctrl_queue = xQueueCreate(CTRL_QUEUE_DEPTH, sizeof(CtrlEvent));
  g_window_queue = xQueueCreate(WINDOW_QUEUE_DEPTH, sizeof(WindowEvent));
  if (g_queue == nullptr || g_ctrl_queue == nullptr || g_window_queue == nullptr) halt("xQueueCreate", ESP_ERR_NO_MEM);

  g_group = csi_group::begin();  // 電波を出す前に起動回数を進める
  for (size_t i = 0; i < MAX_NODES; i++) {
    g_last[i].boot = g_group.seen[i];
    g_seen_boot[i] = g_group.seen[i];
  }
  g_step = default_step();
  g_sd_step = default_sd_step();
  g_rec = g_group.rec;
  if (g_group.channel >= CHANNEL_MIN && g_group.channel <= CHANNEL_MAX) g_channel = g_group.channel;
  g_send_lock = xSemaphoreCreateMutex();
  if (g_send_lock == nullptr) halt("xSemaphoreCreateMutex", ESP_ERR_NO_MEM);
  g_clock.begin(g_group.ok ? g_group.cfg.node : 0, esp_timer_get_time());
  setup_radio();
  check(esp_wifi_get_mac(WIFI_IF_STA, g_mac), "esp_wifi_get_mac");
  Serial.write('\n');
  print_header(Serial);

  char label[CSI_LCD_LABEL_LEN + 1] = "N-";  // 機番号とグループ番号（例: "N1 41d7"）
  if (g_group.ok) snprintf(label, sizeof(label), "N%u %04x", g_group.cfg.node, g_group.cfg.gid);
  csi_lcd_begin(label, "CSI NODE", "fw " CSI_FW_VERSION);
  g_buttons.begin();
  speaker_init();
  const SemaphoreHandle_t bus_lock = xSemaphoreCreateMutex();  // 液晶と SD は同じ SPI バスを使う
  csi_lcd_set_bus_lock(bus_lock);
  node_rec::begin(bus_lock, print_file_header, service_radio);
  begin_join();

  if (xTaskCreate(writer_task, "csi_writer", WRITER_STACK, nullptr, WRITER_PRIORITY, nullptr) != pdPASS) {
    halt("xTaskCreate writer", ESP_ERR_NO_MEM);
  }
  esp_timer_create_args_t slot = {};
  slot.callback = on_slot;
  slot.name = "slot";
  check(esp_timer_create(&slot, &g_slot_timer), "esp_timer_create slot");
  if (g_group.ok && xTaskCreatePinnedToCore(sender_task, "csi_sender", SENDER_STACK, nullptr,
                                            SENDER_PRIORITY, &g_sender, SENDER_CORE) != pdPASS) {
    halt("xTaskCreate sender", ESP_ERR_NO_MEM);
  }
  Serial.flush();
  check(esp_wifi_set_csi(true), "esp_wifi_set_csi");  // 見出しの後に
  csi_boot::start_loop_watchdog();
}

// ---- 制御パケットを送る（loop だけが呼ぶ。通し番号が前後しないように） --------------------

static CtrlPacket g_last_sent = {};  // 試験用（REPLAY）に残す
#if CSI_NODE_TEST
static CtrlPacket g_last_stop = {};  // 試験用（REPLAYSTOP）: 最後に送った「停止」の合図
#endif

static Ledger own_ledger() {
  // 開始を受け取ってから自分のファイルを開くまでは、行の数がまだ前の記録のもの
  const bool opened = g_rec.rec == 0 || g_open_sid == g_rec.sid;
  const node_rec::Counts c = opened ? node_rec::counts() : node_rec::Counts{0, 0};
  Ledger l = {};
  l.tx_seq = g_seq;
  l.tx_fail = g_send_err + g_cb_fail;
  l.rows = c.rows;
  l.rows_lost = c.rows_lost;
  l.skipped = g_sd_skipped;
  l.dropped = g_dropped;
  for (uint8_t n = 1; n <= MAX_NODES; n++) {
    if (n != g_group.cfg.node) l.heard[n - 1] = g_heard_n[n - 1];
  }
  return l;
}

static StateBody state_body() {
  const int32_t left = static_cast<int32_t>(g_start_at_ms - millis());
  StateBody b = {};
  b.epoch = g_rec.epoch;
  b.sid = g_rec.sid;
  b.rec = g_rec.rec;
  b.by = g_rec.by;
  b.start_in_ms = g_rec.rec != 0 && left > 0 ? static_cast<uint16_t>(left) : 0;
  b.sd = static_cast<uint8_t>(node_rec::state());
  b.time_src = node_time::direct() ? 2 : node_time::known() ? 1 : 0;
  b.tz_min = node_time::tz_min();
  b.unix_ms = node_time::unix_ms();
  b.ledger = own_ledger();
  const int64_t now = esp_timer_get_time();
  portENTER_CRITICAL(&g_clock_mux);
  const csi_clock::Beacon c = g_clock.beacon(now, g_rec.rec != 0);
  portEXIT_CRITICAL(&g_clock_mux);
  b.clock = c.clock;
  b.hop = c.hop;
  b.clock_ref = c.ref;
  b.clock_ref_age = c.ref_age;
  b.roster_digest = csi_group::roster_digest(g_group.cfg);
  b.mesh_us = c.mesh_us;
  b.start_us = g_rec.rec != 0 && g_start_clock != 0 && g_start_clock == c.clock ? g_start_mesh : -1;
  return b;
}

static void send_packet(uint8_t cmd, uint16_t arg, uint32_t ref, const void *body) {
  static uint32_t s_ctr = 0;
  if (!g_group.ok || g_radio_off || g_muted) return;
  CtrlPacket c = {CTRL_MAGIC, CTRL_VERSION, g_group.cfg.gid, g_group.cfg.node, cmd, arg, ref,
                  g_group.boot, ++s_ctr, {}, {}};
  memcpy(c.body, body, sizeof(c.body));
  if (!csi_auth::sign(g_group.key, reinterpret_cast<const uint8_t *>(&c), CTRL_SIGNED_LEN, c.tag)) return;
  radio_send(&c, sizeof(c), false, 0);
  g_last_sent = c;
#if CSI_NODE_TEST
  if (cmd == CTRL_HELLO && g_rec.epoch > 0 && g_rec.rec == 0) g_last_stop = c;
#endif
}

static void send_ctrl(uint8_t cmd, uint16_t arg, uint32_t ref) {
  const StateBody b = state_body();
  send_packet(cmd, arg, ref, &b);
}

// ---- 一覧（機番号と MAC）の配布 --------------------------------------------------
// 合図に一覧の版を載せ、古い機を見つけた機が新しい一覧を送る。受けた機は、記録していなければ
// 少し待って（ほかの機にも伝わるように）NVS に置き、再起動して反映する。記録中は止まるまで待つ。

constexpr uint32_t ROSTER_BURST = 3;             // 新しい一覧を続けて送る回数
constexpr uint32_t ROSTER_BURST_GAP_MS = 150;    // その間隔 [ms]
constexpr uint32_t ROSTER_SPREAD_MS = 600;       // 受け取ってから反映するまで [ms]
constexpr uint32_t ROSTER_RESEND_MS = 1000;      // 古い機がいるとき、送り直す間隔 [ms]
constexpr uint32_t ROSTER_JITTER_MS = 200;       // 何台もが同時に送らないようにずらす幅 [ms]
constexpr uint32_t ROSTER_LEAVE_WAIT_MS = 10000;  // 外された機が、ほかの機に伝わるのを待つ上限 [ms]
static csi_group::Config g_next;           // 反映待ちの一覧
static bool g_next_ok = false;
static bool g_next_leave = false;          // 自分は外された（登録を消して抜ける）
static uint32_t g_next_ms = 0;             // 反映まで待ち始めた時刻 [ms]
static uint32_t g_roster_burst = 0;
static uint32_t g_roster_sent_ms = 0;
static uint32_t g_roster_due_ms = 0;       // 古い機のために送る時刻 [ms]（0 = 予定なし）
static uint16_t g_roster_failed = 0;       // NVS に置けなかった版（書き直し続けない）

static uint16_t best_roster() { return g_next_ok ? g_next.roster : g_group.cfg.roster; }

static void send_hello() {
  const uint32_t pending = g_next_ok ? g_next.roster : 0;
  send_ctrl(CTRL_HELLO, g_channel, pending << 16 | g_group.cfg.roster);
}

static void send_roster(const csi_group::Config &cfg) {
  RosterBody b = {};
  memcpy(b.macs, cfg.macs, sizeof(b.macs));
  send_packet(CTRL_ROSTER, cfg.roster, 0, &b);
  g_roster_sent_ms = millis();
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
  if (g_rec.rec != 0) {
    note_printf("# err cmd=CH reason=recording\n");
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
      send_hello();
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
  send_hello();  // 始めた機がすぐ確かめられるように
  note_printf("# channel now=%u by=%u why=%s result=%s\n", g_channel, from_node, why,
              reason == nullptr ? "ok" : reason);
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

// ---- 記録の共有（開始・停止） ---------------------------------------------------

struct PeerState {  // 他の機が合図で伝えてきた状態（loop だけが読み書きする）
  uint32_t epoch = 0;
  uint8_t sd = 0;  // node_rec::Sd
  uint32_t copy_sid = 0;  // 最後に帳簿の控えを書いた記録と、その時刻 [ms]
  uint32_t copy_ms = 0;
  uint16_t roster = 0;       // 使っている一覧の版（0 = まだ聞いていない）
  uint16_t roster_next = 0;  // 反映待ちの版（0 = 無し）
  uint8_t roster_digest = 0;
};
static PeerState g_peer_state[MAX_NODES];
static uint32_t g_burst = 0;             // 合図をすぐに送る残りの回数
static bool g_receipt_due = false;       // 開始・停止の受領をまだまとめていない
static uint32_t g_receipt_at_ms = 0;
static const char *g_ack_cmd = nullptr;  // シリアルから受けた MSTART・MSTOP の応答を待っている
static bool g_rows_started = false;
static bool g_closing = false;           // 停止の後、伝票と受領を書くために閉じずにいる
static uint32_t g_close_at_ms = 0;
static bool g_joining = false;           // 起動の後、仲間の合図を待っている
static uint32_t g_join_until_ms = 0;
static bool g_heard = false;             // 起動の後、仲間の合図を聞いた

// 記録の状態を変える（自分の操作か、他の機から聞いた新しい状態）
// start_clock は start_mesh を測った時計の番号、known は start_at_ms がグループの開始の時刻か
static void set_state(const csi_rec::RecState &next, uint32_t start_at_ms, int64_t start_mesh,
                      uint32_t start_clock, bool known, uint8_t from) {
  g_rec = next;
  g_group.rec = next;
  // 電源が切れても続きから始められるように、配る前に残す。記録中のチャンネルも残す（起動したときに同じ所を聞く）
  if (!csi_group::save_rec(next)) note_printf("# err cmd=prefs reason=rec\n");
  if (next.rec != 0 && g_channel != g_group.channel) {
    g_group.channel = g_channel;
    if (!csi_group::save_channel(g_channel)) note_printf("# err cmd=prefs reason=channel\n");
  }
  g_start_at_ms = start_at_ms;
  g_start_mesh = start_mesh;
  g_start_clock = start_clock;
  g_rec_from_ms = esp_timer_get_time() / US_PER_MS + static_cast<int32_t>(start_at_ms - millis());
  g_rec_from_known = known;
  g_burst = STATE_BURST;
  if (next.rec != 0 && next.sid != g_open_sid) g_rows_started = false;  // 前の記録の値を画面に出さない
  g_mark_flash_until_ms = millis();  // 「MARK n OK」が残っていても、開始・停止をすぐ画面に出す
  g_receipt_due = true;
  g_receipt_at_ms = millis() + RECEIPT_WAIT_MS;
  note_printf("# mesh state epoch=%lu rec=%u sid=%08lx by=%u from=%u start_in_ms=%ld\n",
              (unsigned long)next.epoch, next.rec, (unsigned long)next.sid, next.by, from,
              next.rec != 0 ? static_cast<long>(static_cast<int32_t>(start_at_ms - millis())) : 0L);
}

static void command_start(const char *source, bool reply) {
  const char *reason = !g_group.ok ? "no_key" : g_joining ? "joining" : g_rec.rec != 0 ? "already_recording"
                                                                                      : nullptr;
  if (reason != nullptr) {
    if (!reply) speaker_beep(BEEP_NOT_REC_HZ, BEEP_NOT_REC_MS);
    note_printf("# err cmd=MSTART reason=%s sid=%08lx\n", reason, (unsigned long)g_rec.sid);
    return;
  }
  if (!reply) speaker_beep(BEEP_START_HZ, BEEP_START_MS);
  csi_rec::RecState next;
  next.epoch = g_rec.epoch + 1;
  next.sid = esp_random() | 1u;  // 0 は「無し」の印
  next.rec = 1;
  next.by = g_group.cfg.node;
  g_ack_cmd = reply ? "MSTART" : nullptr;
  note_printf("# mesh start source=%s\n", source);
  // 全機が同じ一巡から記録を始められるように、共通の時計の時刻で予告する
  bool ready = false;
  const int64_t now = mesh_now(&ready);
  int64_t start = now + START_DELAY_MS * US_PER_MS;
  start -= start % csi_clock::ROUND_US;
  set_state(next, millis() + (ready ? static_cast<uint32_t>((start - now) / US_PER_MS) : START_DELAY_MS),
            ready ? start : -1, ready ? g_clock.clock() : 0, true, next.by);
}

static void command_stop(const char *source, bool reply) {
  const char *reason = !g_group.ok ? "no_key" : g_joining ? "joining" : g_rec.rec == 0 ? "not_recording"
                                                                                      : nullptr;
  if (reason != nullptr) {
    if (!reply) speaker_beep(BEEP_NOT_REC_HZ, BEEP_NOT_REC_MS);
    note_printf("# err cmd=MSTOP reason=%s\n", reason);
    return;
  }
  if (!reply) speaker_beep(BEEP_STOP_HZ, BEEP_STOP_MS);
  csi_rec::RecState next = g_rec;
  next.epoch++;
  next.rec = 0;
  next.by = g_group.cfg.node;
  g_ack_cmd = reply ? "MSTOP" : nullptr;
  note_printf("# mesh stop source=%s\n", source);
  set_state(next, millis(), -1, 0, true, next.by);
}

// 帳簿を 1 行書く（# ledger）。rx_us は、この行を書いた機の受信時刻（まだ何も受けていなければ -1）
static void write_ledger(uint8_t node, uint32_t boot, const Ledger &l) {
  char heard[MAX_NODES * 14 + 1] = "-";
  size_t pos = 0;
  for (uint8_t n = 1; n <= MAX_NODES; n++) {
    if (n == node || csi_group::is_zero_mac(g_group.cfg.macs[n - 1])) continue;
    pos += snprintf(heard + pos, sizeof(heard) - pos, "%s%u:%lu", pos ? "," : "", n,
                    (unsigned long)l.heard[n - 1]);
  }
  uint32_t rx_us = 0;
  const bool have = rx_us_at(millis(), &rx_us);
  note_printf("# ledger node=%u via=%s boot=%lu rx_us=%lld tx_seq=%lu tx_fail=%lu rows=%lu rows_lost=%lu "
              "skipped=%lu dropped=%lu heard=%s\n",
              node, node == g_group.cfg.node ? "self" : "air", (unsigned long)boot,
              have ? static_cast<long long>(rx_us) : -1LL, (unsigned long)l.tx_seq,
              (unsigned long)l.tx_fail, (unsigned long)l.rows, (unsigned long)l.rows_lost,
              (unsigned long)l.skipped, (unsigned long)l.dropped, heard);
}

// 他の機の帳簿の控えを、同じ記録の間だけ書く
static void copy_ledger(const CtrlEvent &ev, const StateBody &b) {
  PeerState &p = g_peer_state[ev.node - 1];
  if (g_open_sid == 0 || b.sid != g_open_sid) return;
  if (p.copy_sid == b.sid && millis() - p.copy_ms < (b.rec != 0 ? LEDGER_COPY_MS : LEDGER_CLOSE_MS)) return;
  p.copy_sid = b.sid;
  p.copy_ms = millis();
  write_ledger(ev.node, ev.boot, b.ledger);
}

// 時計が変わった出来事を書く（時刻が飛びうるので、記録にも残す）
static void note_clock(csi_clock::Event ev, uint8_t from) {
  static const char *const NAMES[] = {"none", "start", "adopt", "step", "takeover", "foreign"};
  static uint32_t s_foreign_ms = 0;
  if (ev == csi_clock::Event::NONE) return;
  if (ev == csi_clock::Event::FOREIGN) {  // 合図のたびに来るので、間を空ける
    if (s_foreign_ms != 0 && millis() - s_foreign_ms < 10 * REPORT_INTERVAL_MS) return;
    s_foreign_ms = millis() | 1u;
  }
  bool ready = false;
  const int64_t now = mesh_now(&ready);
  note_printf("# mesh clock event=%s from=%u clock=%08lx hop=%u mesh_us=%lld\n",
              NAMES[static_cast<uint8_t>(ev)], from, (unsigned long)g_clock.clock(), g_clock.hop(),
              (long long)now);
}

static void handle_clock(const CtrlEvent &ev, const StateBody &b) {
  csi_clock::Beacon c;
  c.clock = b.clock;
  c.hop = b.hop;
  c.ref = b.clock_ref;
  c.ref_age = b.clock_ref_age;
  c.rec = b.rec != 0;
  c.mesh_us = b.mesh_us;
  portENTER_CRITICAL(&g_clock_mux);
  const csi_clock::Event e = g_clock.hello(ev.node, c, ev.rx_us, g_rec.rec != 0);
  portEXIT_CRITICAL(&g_clock_mux);
  note_clock(e, ev.node);
}

static void poll_clock() {
  if (!g_group.ok || g_radio_off) return;
  const uint32_t random = esp_random();
  const int64_t now = esp_timer_get_time();
  portENTER_CRITICAL(&g_clock_mux);
  const csi_clock::Event e = g_clock.poll(now, random);
  portEXIT_CRITICAL(&g_clock_mux);
  note_clock(e, g_group.cfg.node);
}

// 1 秒ごと: 共通の時計と、CSI の行の受信時刻の対応（csikit merge が、記録中のずれを確かめる）
static void report_clock() {
  const int64_t now = esp_timer_get_time();
  portENTER_CRITICAL(&g_clock_mux);
  const csi_clock::MeshClock c = g_clock;
  g_ts.tick();
  const uint32_t off = g_ts.value();
  const bool known = g_ts.known();
  portEXIT_CRITICAL(&g_clock_mux);
  if (!c.ready() || !known) return;
  note_printf("# sync clock=%08lx mesh_us=%lld rx_us=%lu hop=%u src=%u locked=%u adj_us=%ld windows=%lu "
              "late=%lu\n",
              (unsigned long)c.clock(), (long long)c.mesh(now),
              (unsigned long)(static_cast<uint32_t>(now) - off), c.hop(), c.source(), c.locked() ? 1u : 0u,
              (long)c.last_adjust_us(), (unsigned long)c.windows(),
              (unsigned long)g_round_late);
}

// 一覧を、ほかの機と重ならないように少しずらして送る（続けては送らない）
static void schedule_roster() {
  if (g_roster_due_ms != 0) return;
  if (g_roster_sent_ms != 0 && millis() - g_roster_sent_ms < ROSTER_RESEND_MS) return;
  g_roster_due_ms = (millis() + esp_random() % ROSTER_JITTER_MS) | 1u;
}

// 合図に載った一覧の版: 相手が古ければ一覧を送る。相手の方が新しければ、自分の古い一覧を送って知らせる
// （外された機や、留守の間に番号の変わった機は、相手の一覧に無く、合図を読んでもらえないため）
static void handle_roster_version(const CtrlEvent &ev, const StateBody &b) {
  PeerState &p = g_peer_state[ev.node - 1];
  p.roster = static_cast<uint16_t>(ev.ref);
  p.roster_next = static_cast<uint16_t>(ev.ref >> 16);
  p.roster_digest = b.roster_digest;
  const uint16_t have = p.roster > p.roster_next ? p.roster : p.roster_next;
  if (have != best_roster()) schedule_roster();
}

// 途中から加わった機（再起動・後から電源を入れた）: 同じ記録の仲間から開始の時刻を受け取る（液晶の経過時間）
static void adopt_start(const CtrlEvent &ev, const StateBody &b) {
  if (g_rec.rec == 0 || g_rec_from_known || b.rec == 0 || b.sid != g_rec.sid) return;
  if (b.clock == 0 || b.start_us < 0 || b.mesh_us < b.start_us) return;
  // 同じ合図に載った 2 つの時刻の差なので、この機の時計が揃う前でも使える
  const int64_t elapsed_ms = (b.mesh_us - b.start_us) / US_PER_MS + (millis() - ev.rx_ms);
  g_rec_from_ms = esp_timer_get_time() / US_PER_MS - elapsed_ms;
  g_rec_from_known = true;
  g_start_mesh = b.start_us;
  g_start_clock = b.clock;
  note_printf("# mesh elapsed from=%u ms=%lld\n", ev.node, (long long)elapsed_ms);
}

// 他の機の合図: 新しい記録の状態を採り、日時を受け取る
static void handle_state(const CtrlEvent &ev) {
  StateBody b;
  memcpy(&b, ev.body, sizeof(b));
  g_heard = true;
  handle_clock(ev, b);
  g_peer_state[ev.node - 1].epoch = b.epoch;
  g_peer_state[ev.node - 1].sd = b.sd;
  if (ev.cmd == CTRL_HELLO) handle_roster_version(ev, b);
  copy_ledger(ev, b);
  // 日時: 知らなければ受け取る。自分で知った機からは毎回受け取り直す（進み方の差をためない）
  if (b.time_src != 0 && !node_time::direct() && (!node_time::known() || b.time_src == 2)) {
    const bool first = !node_time::known();
    node_time::apply(b.unix_ms + (millis() - ev.rx_ms), b.tz_min, node_time::RELAY);
    if (first) {
      char iso[40];
      node_time::format_iso(iso, sizeof(iso));
      note_printf("# time source=relay from=%u now=%s\n", ev.node, iso);
    }
  }
  csi_rec::RecState next;
  next.epoch = b.epoch;
  next.sid = b.sid;
  next.rec = b.rec != 0 ? 1 : 0;
  next.by = b.by;
  if (!csi_rec::newer(next, g_rec)) {
    adopt_start(ev, b);
    return;
  }
  // 一覧の古い機の記録には加わらない（その機はこちらの電波を数えない。止まって一覧が揃ってから従う）
  if (next.rec != 0 && g_peer_state[ev.node - 1].roster < g_group.cfg.roster) return;
  uint32_t start_at_ms = ev.rx_ms + b.start_in_ms;
  bool ready = false;
  const int64_t now = mesh_now(&ready);
  if (b.start_us >= 0 && b.start_in_ms > 0 && ready && b.clock == g_clock.clock()) {
    const int64_t left_ms = (b.start_us - now) / US_PER_MS;
    if (left_ms >= 0 && left_ms <= 2 * START_DELAY_MS) start_at_ms = millis() + static_cast<uint32_t>(left_ms);
  }
  set_state(next, start_at_ms, b.start_us, b.clock, b.start_in_ms > 0, ev.node);
  adopt_start(ev, b);
}

// 受信の一覧（# rxlist）と送信の一覧（# txlist）の書き出し。all ならたまりかけの分も出す
static void write_window(const WindowEvent &ev) {
  char hex[2 * sizeof(ev.w.bits) + 1];
  for (size_t i = 0; i < sizeof(ev.w.bits); i++) snprintf(hex + 2 * i, 3, "%02x", ev.w.bits[i]);
  note_printf("# %s node=%u boot=%lu base=%lu bits=%s\n", ev.node == g_group.cfg.node ? "txlist" : "rxlist",
              ev.node, (unsigned long)ev.w.boot, (unsigned long)ev.w.base, hex);
}

static void poll_windows(bool all) {
  WindowEvent ev;
  while (xQueueReceive(g_window_queue, &ev, 0) == pdTRUE) write_window(ev);
  for (uint8_t n = 1; n <= MAX_NODES; n++) {
    if (!all && millis() - g_window_ms[n - 1] < WINDOW_IDLE_MS) continue;
    ev.node = n;
    portENTER_CRITICAL(&g_seq_mux);
    ev.w = g_windows[n - 1];
    g_windows[n - 1] = csi_rec::RxWindow();
    portEXIT_CRITICAL(&g_seq_mux);
    if (ev.w.n > 0) write_window(ev);
  }
}

// 開始・停止の伝票。全機が同じ epoch・sid で自分の記録に書く
static void write_ticket(const char *kind) {
  uint32_t rx_us = 0;
  const bool have = rx_us_at(millis(), &rx_us);  // まだ何も受けていなければ -1
  note_printf("# ticket kind=%s epoch=%lu sid=%08lx by=%u rx_us=%lld\n", kind, (unsigned long)g_rec.epoch,
              (unsigned long)g_open_sid, g_rec.by, have ? static_cast<long long>(rx_us) : -1LL);
  write_ledger(g_group.cfg.node, g_group.boot, own_ledger());
}

struct Masks {  // 状態ごとの機の集まり（自分を含む）
  uint16_t ok, recording, no_card, error, busy;
};
static Masks group_masks() {
  Masks m = {};
  for (uint8_t n = 1; n <= MAX_NODES; n++) {
    const uint16_t bit = node_bit(n);
    const bool me = n == g_group.cfg.node;
    if (!me && ((others_mask() & bit) == 0 || !peer_alive(n, PEER_LOST_MS) ||
                g_peer_state[n - 1].epoch != g_rec.epoch)) {
      continue;
    }
    m.ok |= bit;
    switch (me ? node_rec::state() : static_cast<node_rec::Sd>(g_peer_state[n - 1].sd)) {
      case node_rec::Sd::RECORDING: m.recording |= bit; break;
      case node_rec::Sd::NO_CARD: m.no_card |= bit; break;
      case node_rec::Sd::ERROR: m.error |= bit; break;
      case node_rec::Sd::READY: m.busy |= bit; break;
    }
  }
  return m;
}

// 開始・停止の受領をまとめる。全機が揃えばシリアルにすぐ答え、記録には決まった時刻に書く
static void poll_receipt() {
  if (!g_receipt_due && g_ack_cmd == nullptr) return;
  const Masks m = group_masks();
  const uint16_t all = csi_group::member_mask(g_group.cfg);
  const bool timeout = static_cast<int32_t>(millis() - g_receipt_at_ms) >= 0;
  const bool settled = m.ok == all && (g_rec.rec == 0 || (g_rows_started && m.busy == 0));
  if (!timeout && !(settled && g_ack_cmd != nullptr)) return;
  char ok[NODES_TEXT_LEN], missing[NODES_TEXT_LEN], rec[NODES_TEXT_LEN], none[NODES_TEXT_LEN],
      error[NODES_TEXT_LEN];
  format_nodes(ok, sizeof(ok), m.ok);
  format_nodes(missing, sizeof(missing), all & ~m.ok);
  format_nodes(rec, sizeof(rec), m.recording);
  format_nodes(none, sizeof(none), m.no_card);
  format_nodes(error, sizeof(error), m.error | (g_rec.rec != 0 ? m.busy : 0));
  if (g_ack_cmd != nullptr) {
    note_printf("# ack cmd=%s sid=%08lx epoch=%lu nodes=%u ok=%s missing=%s recording=%s no_card=%s "
                "error=%s\n",
                g_ack_cmd, (unsigned long)g_rec.sid, (unsigned long)g_rec.epoch, g_group.cfg.count, ok,
                missing, rec, none, error);
    g_ack_cmd = nullptr;
  }
  if (timeout && g_receipt_due) {
    g_receipt_due = false;
    note_printf("# receipt kind=%s epoch=%lu sid=%08lx ok=%s missing=%s recording=%s no_card=%s error=%s\n",
                g_rec.rec != 0 ? "start" : "stop", (unsigned long)g_rec.epoch, (unsigned long)g_rec.sid, ok,
                missing, rec, none, error);
  }
}

// 記録の状態に合わせて、SD のファイルを開く・行を受け付ける・閉じる
static void poll_session() {
  static bool s_resume = true;  // 起動してから最初に開くファイルは「再開」
  if (g_joining || !g_group.ok) return;
  const uint32_t now = millis();
  const bool want = g_rec.rec != 0;
  if (g_open_sid != 0 && !g_closing && (!want || g_rec.sid != g_open_sid)) {
    node_rec::rows(false);
    poll_windows(true);
    write_ticket("stop");
    g_closing = true;
    g_close_at_ms = now + CLOSE_WAIT_MS;
  }
  if (g_closing && (want || static_cast<int32_t>(now - g_close_at_ms) >= 0)) {
    g_closing = false;
    g_open_sid = 0;
    node_rec::close("group");
  }
  if (!want) {
    s_resume = false;
    return;
  }
  // ファイルを開く間は loop が進まない。先に開始の合図を送り終え、他の機が遅れて開かないようにする
  if (g_open_sid == 0 && g_burst > 0 && static_cast<int32_t>(now - g_start_at_ms) < 0) return;
  if (g_open_sid == 0) {
    g_open_sid = g_rec.sid;
    g_rows_started = false;
    g_mark_count = 0;
    g_sd_step = g_step_auto ? default_sd_step() : g_sd_step;
    const char *source = s_resume ? "resume" : "start";
    print_session(Serial, source);  // PC につないだ記録にも残す（SD には見出しとして入る）
    node_rec::open(g_rec.sid, g_group.boot, g_group.cfg.node, source,
                   static_cast<int32_t>(g_start_at_ms - millis()));
  }
  if (!g_rows_started && static_cast<int32_t>(millis() - g_start_at_ms) >= 0) {
    g_rows_started = true;
    poll_windows(true);  // 始める前に受けた分は、ここまでの行として分けておく
    node_rec::rows(true);
    write_ticket(s_resume ? "resume" : "start");
    s_resume = false;
  }
}

// 新しい一覧を受け取る（電波か、シリアルの ROSTER）。反映は poll_roster
static csi_group::Take offer_roster(const csi_group::Config &want, uint8_t from) {
  if (want.roster == g_roster_failed) return csi_group::Take::OLD;
  csi_group::Config base = g_group.cfg;
  base.roster = best_roster();
  csi_group::Config next;
  const csi_group::Take take = csi_group::take_roster(base, want, g_mac, &next);
  if (take == csi_group::Take::OLD || take == csi_group::Take::BAD) return take;
  g_next = next;
  g_next_ok = true;
  g_next_leave = take == csi_group::Take::LEAVE;
  g_next_ms = millis();
  g_roster_burst = ROSTER_BURST;  // 聞いた機もすぐに送る（始めた機から直接届かない機のため）
  g_burst = STATE_BURST;
  note_printf("# roster next=%u now=%u nodes=%u from=%u leave=%u recording=%u\n", next.roster,
              g_group.cfg.roster, next.count, from, g_next_leave ? 1u : 0u, g_rec.rec);
  return take;
}

// 新しい一覧にいて、まだ新しい版を持っていない（と合図で言っている）機
static uint16_t roster_behind() {
  uint16_t mask = 0;
  const uint16_t want = csi_group::member_mask(g_next_ok ? g_next : g_group.cfg) & alive_mask();
  for (uint8_t n = 1; n <= MAX_NODES; n++) {
    const PeerState &p = g_peer_state[n - 1];
    if ((want & node_bit(n)) != 0 && p.roster < best_roster() && p.roster_next < best_roster()) {
      mask |= node_bit(n);
    }
  }
  return mask;
}

static void poll_roster() {
  if (!g_group.ok) return;
  const uint32_t now = millis();
  if (g_roster_asked) {
    g_roster_asked = false;
    schedule_roster();
  }
  if (g_roster_due_ms != 0 && static_cast<int32_t>(now - g_roster_due_ms) >= 0) {
    g_roster_due_ms = 0;
    // 待つ間にほかの機が同じ一覧を送っていたら、重ねて送らない
    if (g_roster_heard != best_roster() || now - g_roster_heard_ms > ROSTER_JITTER_MS) {
      send_roster(g_next_ok ? g_next : g_group.cfg);
    }
  }
  if (!g_next_ok) return;
  if (g_roster_burst > 0 && now - g_roster_sent_ms >= ROSTER_BURST_GAP_MS) {
    g_roster_burst--;
    send_roster(g_next);
  }
  // 記録と、その後始末（伝票・受領・ファイルを閉じる）が済むまで反映しない
  if (g_rec.rec != 0 || g_open_sid != 0 || g_closing || g_receipt_due || g_ack_cmd != nullptr || g_joining) {
    g_next_ms = now;
    return;
  }
  if (now - g_next_ms < ROSTER_SPREAD_MS) return;
  if (g_next_leave) {
    const uint16_t behind = roster_behind();
    if (behind != 0 && now - g_next_ms < ROSTER_LEAVE_WAIT_MS) {
      if (now - g_roster_sent_ms >= ROSTER_RESEND_MS) send_roster(g_next);
      return;
    }
    char missing[NODES_TEXT_LEN];
    format_nodes(missing, sizeof(missing), behind);
    const char *reason = csi_group::clear();
    note_printf("# roster left roster=%u missing=%s result=%s\n", g_next.roster, missing,
                reason == nullptr ? "ok" : reason);
    if (reason == nullptr) csi_group::restart();
  } else {
    const bool ok = csi_group::save_config(g_next, g_group);
    note_printf("# roster apply roster=%u node=%u nodes=%u result=%s\n", g_next.roster, g_next.node,
                g_next.count, ok ? "ok" : "nvs_write");
    if (ok) csi_group::restart();
  }
  g_roster_failed = g_next.roster;
  g_next_ok = false;
}

static void begin_join() {
  // 記録中に再起動したか、NTP を使う設定なら、まず仲間の合図を聞く（記録の状態・日時を受け取れれば NTP は要らない）
  g_joining = g_rec.rec != 0 || node_time::wifi_configured();
  g_join_until_ms = millis() + (g_group.ok ? JOIN_WAIT_MS : 0);
}

static void poll_join() {
  if (!g_joining) return;
  const bool timeout = static_cast<int32_t>(millis() - g_join_until_ms) >= 0;
  if (!timeout && !(g_heard && (node_time::known() || !node_time::wifi_configured()))) return;
  // 記録中の仲間がいれば、日時が分からなくても先に合流する（NTP の間は受けられない）
  if (!node_time::known() && node_time::wifi_configured() && !(g_heard && g_rec.rec != 0)) {
    g_radio_off = true;
    csi_boot::wait_ms(2 * LOOP_DELAY_MS);  // 送信タスクの送りかけを待つ
    esp_wifi_set_csi(false);
    esp_wifi_set_promiscuous(false);
    esp_now_deinit();
    node_time::ntp_sync();
    setup_radio();
    check(esp_wifi_set_csi(true), "esp_wifi_set_csi");
    g_radio_off = false;
  }
  g_joining = false;
  g_start_at_ms = millis();
  if (!g_rec_from_known) g_rec_from_ms = esp_timer_get_time() / US_PER_MS;
  note_printf("# mesh join heard=%u rec=%u sid=%08lx epoch=%lu time_source=%s\n", g_heard ? 1u : 0u,
              g_rec.rec, (unsigned long)g_rec.sid, (unsigned long)g_rec.epoch, node_time::source_name());
}

// ---- 印（伝票） ---------------------------------------------------------------

struct OutMark {  // 自分が付けた印（全機の受領が揃うまで送り直す）
  bool active = false;
  bool reply = false;  // シリアルから受けた（応答を返す）
  MarkBody body = {};
  uint32_t pressed_ms = 0;
  uint32_t next_ms = 0;
  uint32_t sent = 0;
  uint16_t acked = 0;
};
constexpr size_t OUT_MARKS = 8;
static OutMark g_out_marks[OUT_MARKS];
struct SeenMark {
  uint32_t boot;
  uint32_t n;
  uint8_t node;
};
constexpr size_t SEEN_MARKS = 32;
static SeenMark g_seen_marks[SEEN_MARKS] = {};
static size_t g_seen_next = 0;

static bool seen_mark(const MarkBody &b) {
  for (const SeenMark &s : g_seen_marks) {
    if (s.node == b.node && s.boot == b.boot && s.n == b.n) return true;
  }
  g_seen_marks[g_seen_next++ % SEEN_MARKS] = {b.boot, b.n, b.node};
  return false;
}

static uint16_t age_ms(uint32_t since_ms) {
  const uint32_t age = millis() - since_ms;
  return age < UINT16_MAX ? static_cast<uint16_t>(age) : UINT16_MAX;
}

static void format_ev(char *out, size_t n, const MarkBody &b) {
  snprintf(out, n, "%u-%lu-%lu", b.node, (unsigned long)b.boot, (unsigned long)b.n);
}

// 印を自分の記録に書く。押した時刻は、この機の受信時刻に直して残す（遅れて届いても位置がずれない）
static void write_mark(const MarkBody &b, uint32_t pressed_ms, const char *source) {
  char ev[32];
  char label[MARK_LABEL_LEN + 1] = {};
  format_ev(ev, sizeof(ev), b);
  memcpy(label, b.label, MARK_LABEL_LEN);
  uint32_t rx_us = 0;
  const bool have = rx_us_at(pressed_ms, &rx_us);
  if (b.kind == MARK_CANCEL) {
    note_printf("# cancel ev=%s target=%s sid=%08lx from=%u\n", ev, label, (unsigned long)b.sid, b.node);
    return;
  }
  g_mark_count++;
  g_mark_flash_until_ms = millis() + MARK_FLASH_MS;
  char us[12] = "-1";
  if (have) snprintf(us, sizeof(us), "%lu", (unsigned long)rx_us);
  note_printf("# mark ev=%s label=%s rx_us=%s sid=%08lx from=%u source=%s age_ms=%u recording=%u\n", ev,
              label, us, (unsigned long)b.sid, b.node, source, age_ms(pressed_ms),
              node_rec::rows_on() ? 1u : 0u);
}

static bool valid_label(const char *text) {
  const size_t n = strlen(text);
  if (n == 0 || n > MARK_LABEL_LEN) return false;
  for (size_t i = 0; i < n; i++) {
    if (!isalnum(static_cast<unsigned char>(text[i])) && text[i] != '_' && text[i] != '-') return false;
  }
  return true;
}

static void command_mark(uint8_t kind, const char *label, const char *source, bool reply) {
  static uint32_t s_n = 0;
  const char *cmd = kind == MARK_CANCEL ? "MCANCEL" : "MMARK";
  const uint32_t pressed_ms = millis();
  OutMark *slot = nullptr;
  for (OutMark &o : g_out_marks) {
    if (!o.active) slot = &o;
  }
  const char *reason = !g_group.ok                                ? "no_key"
                       : g_rec.rec == 0 || g_open_sid != g_rec.sid ? "not_recording"
                       : !valid_label(label)                       ? "bad_label"
                       : slot == nullptr                           ? "busy"
                                                                   : nullptr;
  if (reason != nullptr) {
    if (!reply) speaker_beep(BEEP_NOT_REC_HZ, BEEP_NOT_REC_MS);
    note_printf("# err cmd=%s reason=%s\n", cmd, reason);
    return;
  }
  if (!reply) speaker_beep(BEEP_MARK_HZ, BEEP_MARK_MS);
  OutMark o;
  o.active = true;
  o.reply = reply;
  o.pressed_ms = pressed_ms;
  o.next_ms = pressed_ms;
  o.body.sid = g_rec.sid;
  o.body.boot = g_group.boot;
  o.body.n = ++s_n;
  o.body.node = g_group.cfg.node;
  o.body.kind = kind;
  memcpy(o.body.label, label, strlen(label));
  write_mark(o.body, pressed_ms, source);
  *slot = o;
}

static void poll_marks() {
  const uint16_t want = others_mask();
  for (OutMark &o : g_out_marks) {
    if (!o.active) continue;
    const bool done = (o.acked & want) == want;
    if (!done && static_cast<int32_t>(millis() - o.next_ms) < 0) continue;
    if (!done && o.sent < MARK_ATTEMPTS) {
      o.sent++;
      o.next_ms = millis() + MARK_RETRY_MS;
      o.body.age_ms = age_ms(o.pressed_ms);
      send_packet(CTRL_MARK, o.body.node, o.body.n, &o.body);
      continue;
    }
    o.active = false;
    char ev[32], ok[NODES_TEXT_LEN], missing[NODES_TEXT_LEN];
    format_ev(ev, sizeof(ev), o.body);
    format_nodes(ok, sizeof(ok), o.acked | node_bit(g_group.cfg.node));
    format_nodes(missing, sizeof(missing), want & ~o.acked);
    note_printf("# receipt kind=mark ev=%s ok=%s missing=%s attempts=%lu\n", ev, ok, missing,
                (unsigned long)o.sent);
    if (o.reply) {
      note_printf("# ack cmd=%s ev=%s ok=%s missing=%s\n", o.body.kind == MARK_CANCEL ? "MCANCEL" : "MMARK",
                  ev, ok, missing);
    }
  }
}

static void handle_mark(const CtrlEvent &ev) {
  MarkBody b;
  memcpy(&b, ev.body, sizeof(b));
  if (ev.cmd == CTRL_MARK_ACK) {
    if (b.node != g_group.cfg.node || b.boot != g_group.boot) return;
    for (OutMark &o : g_out_marks) {
      if (o.active && o.body.n == b.n) o.acked |= node_bit(ev.node);
    }
    return;
  }
  if (b.node == g_group.cfg.node || b.node == 0 || b.node > MAX_NODES) return;  // 自分の印が中継で戻った
  send_packet(CTRL_MARK_ACK, b.node, b.n, &b);  // 送り直しにも毎回答える（受領が届いていないため）
  if (seen_mark(b)) return;
  char label[MARK_LABEL_LEN + 1] = {};
  memcpy(label, b.label, MARK_LABEL_LEN);
  if (!valid_label(label)) return;
  const uint32_t pressed_ms = ev.rx_ms - b.age_ms;
  write_mark(b, pressed_ms, "radio");
  b.age_ms = age_ms(pressed_ms);
  send_packet(CTRL_MARK, b.node, b.n, &b);  // 1 回だけ中継する（印を付けた機から直接届かない機のため）
}

static void handle_ctrl() {
  CtrlEvent ev;
  while (xQueueReceive(g_ctrl_queue, &ev, 0) == pdTRUE) {
    if (ev.cmd == CTRL_MARK || ev.cmd == CTRL_MARK_ACK) {
      handle_mark(ev);
      continue;
    }
    if (ev.cmd == CTRL_ROSTER) {
      RosterBody b;
      memcpy(&b, ev.body, sizeof(b));
      csi_group::Config want;
      want.roster = ev.arg;
      memcpy(want.macs, b.macs, sizeof(want.macs));
      if (offer_roster(want, ev.node) == csi_group::Take::BAD) {
        note_printf("# err cmd=roster reason=bad_members from=%u\n", ev.node);
      }
      continue;
    }
    handle_state(ev);
    if (ev.cmd == CTRL_HELLO) continue;
    if (ev.cmd == CTRL_CH_PREP) {
      if (ev.arg < CHANNEL_MIN || ev.arg > CHANNEL_MAX || g_rec.rec != 0) continue;  // 記録中は変えない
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
  // 記録中は探しに行かない（離れていた機が同じチャンネルに戻って合流できるように）
  if (!g_group.ok || g_prep_node != 0 || alive_mask() != 0 || g_rec.rec != 0 || g_joining) {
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

static const char *sd_name(node_rec::Sd sd) {
  switch (sd) {
    case node_rec::Sd::NO_CARD: return "no_card";
    case node_rec::Sd::READY: return "ready";
    case node_rec::Sd::RECORDING: return "recording";
    case node_rec::Sd::ERROR: return "error";
  }
  return "unknown";
}

static void command_who() {
  char mac[13];
  char peer[13] = "000000000000";
  format_mac(mac, g_mac);
  const uint8_t first = first_peer();
  if (first != 0) format_mac(peer, g_group.cfg.macs[first - 1]);
  note_printf("# who role=node mac=%s channel=%u format=%u tx_mac=%s auth=%s tx_power_dbm=%.2f fw=%s "
              "paired=%u gid=%04x node=%u nodes=%u roster=%u boot=%lu boots=%lu do=%s rec=%u sd=%s time=%s "
              "reason=%s\n",
              mac, g_channel, FORMAT_VERSION, peer, g_group.ok ? "on" : "off_no_key", tx_power_dbm(),
              CSI_FW_VERSION, g_group.ok ? 1u : 0u, g_group.cfg.gid, g_group.cfg.node,
              g_group.cfg.count, g_group.cfg.roster, (unsigned long)g_group.boot,
              (unsigned long)(g_group.boot - g_group.boot0), csi_group::role_name(g_group.role),
              g_rec.rec, sd_name(node_rec::state()), node_time::source_name(), g_group.reason);
}

// 他の機の一覧が、この機の使っている一覧と同じか
static const char *roster_state(uint8_t node) {
  const PeerState &p = g_peer_state[node - 1];
  if (p.roster == 0) return "unknown";
  if (p.roster < g_group.cfg.roster) return "old";
  if (p.roster > g_group.cfg.roster) return "new";
  return p.roster_digest == csi_group::roster_digest(g_group.cfg) ? "same" : "differs";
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
                "rssi_dbm=%d tx_power_dbm=%.2f sd=%s epoch=%lu roster=%u roster_next=%u list=%s\n",
                n, peer_alive(n, PEER_LOST_MS) ? "ok" : p.hello ? "lost" : "never",
                p.hello ? static_cast<long>(millis() - p.hello_ms) : -1L, (unsigned long)p.frames,
                (unsigned long)p.missing, (unsigned long)p.restarts, (unsigned long)p.boot, p.rssi_dbm,
                p.tx_qdbm / QDBM_PER_DBM,
                p.hello ? sd_name(static_cast<node_rec::Sd>(g_peer_state[n - 1].sd)) : "unknown",
                (unsigned long)g_peer_state[n - 1].epoch, g_peer_state[n - 1].roster,
                g_peer_state[n - 1].roster_next, roster_state(n));
  }
  char missing[NODES_TEXT_LEN];
  format_nodes(missing, sizeof(missing), want & ~alive_mask());
  char iso[40] = "-";
  node_time::format_iso(iso, sizeof(iso));
  note_printf("# ack cmd=MSTAT node=%u nodes=%u channel=%u missing=%s rec=%u sid=%08lx epoch=%lu by=%u sd=%s "
              "file=%s now=%s time_source=%s tx_power_dbm=%.2f roster=%u roster_next=%u\n",
              g_group.cfg.node, g_group.cfg.count, g_channel, missing, g_rec.rec, (unsigned long)g_rec.sid,
              (unsigned long)g_rec.epoch, g_rec.by, sd_name(node_rec::state()), node_rec::file_name(), iso,
              node_time::source_name(), tx_power_dbm(), g_group.cfg.roster, g_next_ok ? g_next.roster : 0);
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
  if (g_rec.rec != 0) {
    note_printf("# err cmd=ROLE reason=recording\n");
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
    g_sd_step = default_sd_step();
  } else if (csi_group::parse_uint(arg, 1, csi_group::MAX_STEP, &v) && csi_group::valid_step(v)) {
    g_step_auto = false;
    g_step = static_cast<uint8_t>(v);
    g_sd_step = g_step;
  } else {
    note_printf("# err cmd=STEP reason=bad_arg\n");
    return;
  }
  note_printf("# ack cmd=STEP step=%u sd_step=%u auto=%u\n", g_step, g_sd_step, g_step_auto ? 1u : 0u);
}

// 送り方を変える（再起動で ON）。記録中は断る（送り方は記録の見出しに 1 回だけ書くため）
static void command_slot(const char *arg) {
  SlotMode mode = SlotMode::ON;
  if (strcmp(arg, "OFF") == 0) {
    mode = SlotMode::OFF;
#if CSI_NODE_TEST
  } else if (strcmp(arg, "SAME") == 0) {
    mode = SlotMode::SAME;
#endif
  } else if (strcmp(arg, "ON") != 0) {
    note_printf("# err cmd=SLOT reason=bad_arg\n");
    return;
  }
  if (g_rec.rec != 0) {
    note_printf("# err cmd=SLOT reason=recording\n");
    return;
  }
  uint32_t shift_ms = 0;
  if (mode == SlotMode::OFF) {
    constexpr uint32_t ROUND_MS = csi_clock::ROUND_US / 1000;
    shift_ms = 1 + esp_random() % ROUND_MS;  // 1〜10 ms（一巡の中のどこからでも始まる）
  }
  g_free_shift_ms = shift_ms;
  g_slot_mode = mode;
  note_printf("# ack cmd=SLOT slot=%s shift_ms=%lu\n", slot_name(), (unsigned long)shift_ms);
}

static void command_tx_power(const char *arg) {
  char *end = nullptr;
  const float dbm = strtof(arg, &end);
  if (end == arg || *end != '\0' || !(dbm >= TX_POWER_MIN_DBM && dbm <= TX_POWER_MAX_DBM)) {
    note_printf("# err cmd=TXP reason=out_of_range min=%.0f max=%.0f\n", TX_POWER_MIN_DBM,
                TX_POWER_MAX_DBM);
    return;
  }
  if (g_rec.rec != 0) {
    note_printf("# err cmd=TXP reason=recording\n");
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

// ROSTER: 新しい一覧を受け取り、電波で配ってから反映する（鍵は変わらないので、行に含まない）
static void command_roster(char *arg) {
  csi_group::Config want;
  const char *reason = !g_group.ok ? "no_key" : csi_group::parse_roster(arg, &want);
  if (reason == nullptr) {
    switch (offer_roster(want, 0)) {
      case csi_group::Take::OLD: reason = "not_newer"; break;
      case csi_group::Take::BAD: reason = "bad_members"; break;
      case csi_group::Take::UPDATE:
      case csi_group::Take::LEAVE: break;
    }
  }
  if (reason != nullptr) {
    note_printf("# err cmd=ROSTER reason=%s roster=%u\n", reason, best_roster());
    return;
  }
  note_printf("# ack cmd=ROSTER roster=%u nodes=%u leave=%u recording=%u\n", g_next.roster, g_next.count,
              g_next_leave ? 1u : 0u, g_rec.rec);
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

// 試験用: SD に残す段だけを変える。台数の多いグループでは USB と SD の段が違うので、少ない台数で同じ形を作る。
// 先に STEP で USB の段を決める（STEP は両方を変え、自動の切り替えを止める）
static void command_sd_step(const char *arg) {
  unsigned long v = 0;
  if (g_step_auto || !csi_group::parse_uint(arg, 1, csi_group::MAX_STEP, &v) || !csi_group::valid_step(v)) {
    note_printf("# err cmd=SDSTEP reason=%s\n", g_step_auto ? "auto" : "bad_arg");
    return;
  }
  g_sd_step = static_cast<uint8_t>(v);
  note_printf("# ack cmd=SDSTEP step=%u sd_step=%u\n", g_step, g_sd_step);
}

// 試験用: 直前に送った制御パケットをそのまま流し直す（他の機の ctrl_replay が増えるはず）
static void command_replay() {
  radio_send(&g_last_sent, sizeof(g_last_sent), false, 0);
  note_printf("# ack cmd=REPLAY ctr=%lu\n", (unsigned long)g_last_sent.ctr);
}

// 試験用: 署名だけが違う「実行」を送る（他の機の ctrl_bad が増え、チャンネルは変わらないはず）
static void command_forge() {
  CtrlPacket c = g_last_sent;
  c.cmd = CTRL_CH_PREP;
  c.arg = CHANNEL_MIN;
  c.ctr += 1000;
  radio_send(&c, sizeof(c), false, 0);
  note_printf("# ack cmd=FORGE\n");
}

// 試験用: 一覧を電波に 1 回だけ流す（自分は採らない）。forge なら署名を壊す
static void command_roster_test(const char *name, char *arg, bool forge) {
  csi_group::Config cfg;
  const char *reason = csi_group::parse_roster(arg, &cfg);
  if (reason != nullptr) {
    note_printf("# err cmd=%s reason=%s\n", name, reason);
    return;
  }
  send_roster(cfg);
  if (forge) {  // 版だけを大きく書き換えて、もう 1 回送る（署名が合わなくなる。上の正しい方は古い版を渡して捨てさせる）
    CtrlPacket c = g_last_sent;
    c.arg = 0xFFFF;
    radio_send(&c, sizeof(c), false, 0);
  }
  note_printf("# ack cmd=%s roster=%u\n", name, cfg.roster);
}

static uint32_t g_mute_until_ms = 0;
static uint32_t g_replay_until_ms = 0;

// 試験用: 指定した秒数だけ、電波の届かない所へ移ったふりをする
static void command_mute(const char *arg) {
  g_mute_until_ms = millis() + strtoul(arg, nullptr, 10) * 1000;
  g_muted = true;
  note_printf("# ack cmd=MUTE\n");
}

// 試験用: 時計を捨てて黙り、指定した時間 [ms] の後に起動し直したふりをする（起動の順番を試す）
static void command_late(const char *arg) {
  const uint32_t ms = strtoul(arg, nullptr, 10);
  g_mute_until_ms = millis() + ms;
  g_muted = true;
  portENTER_CRITICAL(&g_clock_mux);
  g_clock = csi_clock::MeshClock();
  g_clock.begin(g_group.cfg.node, esp_timer_get_time() + ms * 1000LL);
  portEXIT_CRITICAL(&g_clock_mux);
  note_printf("# ack cmd=LATE ms=%lu\n", (unsigned long)ms);
}

// 試験用: 録音しておいた「停止」の合図を、指定した秒数だけ流し続ける（記録が止まらないはず）
static void command_replay_stop(const char *arg) {
  if (g_last_stop.magic != CTRL_MAGIC) {
    note_printf("# err cmd=REPLAYSTOP reason=nothing_saved\n");
    return;
  }
  g_replay_until_ms = millis() + strtoul(arg, nullptr, 10) * 1000;
  StateBody b;
  memcpy(&b, g_last_stop.body, sizeof(b));
  note_printf("# ack cmd=REPLAYSTOP epoch=%lu\n", (unsigned long)b.epoch);
}

static void poll_test() {
  if (g_muted && static_cast<int32_t>(millis() - g_mute_until_ms) >= 0) {
    g_muted = false;
    note_printf("# mute end\n");
  }
  if (g_replay_until_ms != 0) {
    radio_send(&g_last_stop, sizeof(g_last_stop), false, 0);
    if (static_cast<int32_t>(millis() - g_replay_until_ms) >= 0) g_replay_until_ms = 0;
  }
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
  if (node_time::command(line) || node_rec::command(line)) return;
  if (strcmp(line, "WHO") == 0) {
    command_who();
  } else if (strcmp(line, "HEAD") == 0) {
    print_header(Serial);
    note_printf("# ack cmd=HEAD\n");
  } else if (strcmp(line, "MSTART") == 0) {
    command_start("serial", true);
  } else if (strcmp(line, "MSTOP") == 0) {
    command_stop("serial", true);
  } else if (strcmp(line, "MMARK") == 0) {
    command_mark(MARK_NOTE, "serial", "serial", true);
  } else if (strncmp(line, "MMARK ", 6) == 0) {
    command_mark(MARK_NOTE, line + 6, "serial", true);
  } else if (strncmp(line, "MCANCEL ", 8) == 0) {
    command_mark(MARK_CANCEL, line + 8, "serial", true);
  } else if (strcmp(line, "MSTAT") == 0) {
    command_mstat();
  } else if (strncmp(line, "CH ", 3) == 0) {
    command_channel(line + 3);
  } else if (strncmp(line, "ROLE ", 5) == 0) {
    command_role(line + 5);
  } else if (strncmp(line, "STEP ", 5) == 0) {
    command_step(line + 5);
  } else if (strncmp(line, "SLOT ", 5) == 0) {
    command_slot(line + 5);
  } else if (strncmp(line, "TXP ", 4) == 0) {
    command_tx_power(line + 4);
  } else if (strncmp(line, "GROUPSET ", 9) == 0) {
    command_group_set(line + 9);
  } else if (strncmp(line, "ROSTER ", 7) == 0) {
    command_roster(line + 7);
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
  } else if (strncmp(line, "SDSTEP ", 7) == 0) {
    command_sd_step(line + 7);
  } else if (strcmp(line, "REPLAY") == 0) {
    command_replay();
  } else if (strcmp(line, "FORGE") == 0) {
    command_forge();
  } else if (strncmp(line, "RSEND ", 6) == 0) {
    command_roster_test("RSEND", line + 6, false);
  } else if (strncmp(line, "RFORGE ", 7) == 0) {
    command_roster_test("RFORGE", line + 7, true);
  } else if (strncmp(line, "MUTE ", 5) == 0) {
    command_mute(line + 5);
  } else if (strncmp(line, "LATE ", 5) == 0) {
    command_late(line + 5);
  } else if (strncmp(line, "REPLAYSTOP ", 11) == 0) {
    command_replay_stop(line + 11);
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

// 書き出しが追いつかない秒が続いたら 1 段下げる（AUTO のときだけ。戻すのは STEP AUTO か次の記録）。
// queue_drops = CSI のキューのあふれ（USB の文字の書き出しが最も重いので、先に USB の段を下げる）、
// sd_drops = SD のバッファのあふれ
static void adjust_step(uint32_t queue_drops, uint32_t sd_drops) {
  static uint32_t s_queue_sec = 0;
  static uint32_t s_sd_sec = 0;
  s_queue_sec = queue_drops > 0 ? s_queue_sec + 1 : 0;
  s_sd_sec = sd_drops > 0 ? s_sd_sec + 1 : 0;
  if (!g_step_auto) return;
  if (s_queue_sec >= STEP_DOWN_AFTER) {
    s_queue_sec = 0;
    if (g_step < csi_group::MAX_STEP) {
      g_step = g_step * 2;
      note_printf("# step dest=usb to=%u reason=dropped\n", g_step);
    } else if (g_sd_step < csi_group::MAX_STEP) {
      g_sd_step = g_sd_step * 2;
      note_printf("# step dest=sd to=%u reason=dropped\n", g_sd_step);
    }
  }
  if (s_sd_sec >= STEP_DOWN_AFTER && g_sd_step < csi_group::MAX_STEP) {
    s_sd_sec = 0;
    g_sd_step = g_sd_step * 2;
    note_printf("# step dest=sd to=%u reason=sd_buffer\n", g_sd_step);
  }
}

// 1 秒ごとの表示に使った値（状態が変わったとき、次の 1 秒を待たずに出し直すため）
static float g_lcd_send_hz = 0.0f;
static float g_lcd_recv_hz = 0.0f;
static float g_lcd_loss_pct = 0.0f;

static void post_lcd(float send_hz, float recv_hz, const float loss_pct) {
  g_lcd_send_hz = send_hz;
  g_lcd_recv_hz = recv_hz;
  g_lcd_loss_pct = loss_pct;
  CsiLcdStatus st = {};
  const uint8_t alive = static_cast<uint8_t>(__builtin_popcount(alive_mask()) + 1);
  char missing[NODES_TEXT_LEN];
  if (!g_group.ok) {
    const bool fresh_board = strcmp(g_group.reason, "not_grouped") == 0;
    st.level = fresh_board ? CSI_LCD_WARN : CSI_LCD_ERROR;
    snprintf(st.state, sizeof(st.state), fresh_board ? "NOT GROUPED" : "NVS ERROR");
  } else if (static_cast<int32_t>(g_mark_flash_until_ms - millis()) > 0) {
    st.level = CSI_LCD_WARN;
    snprintf(st.state, sizeof(st.state), "MARK %lu OK", (unsigned long)g_mark_count);
  } else if (g_rec.rec != 0 && !g_joining && !g_rows_started) {
    st.level = CSI_LCD_WARN;
    snprintf(st.state, sizeof(st.state), "STARTING");
  } else if (g_rec.rec == 0 && node_rec::state() == node_rec::Sd::RECORDING) {
    st.level = CSI_LCD_WARN;  // 止めたが、この機のファイルをまだ閉じていない（電源を切らない）
    snprintf(st.state, sizeof(st.state), "SAVING");
  } else if (g_rec.rec != 0) {
    const Masks m = group_masks();
    const unsigned recording = __builtin_popcount(m.recording);
    const node_rec::Sd sd = node_rec::state();
    st.level = sd == node_rec::Sd::ERROR           ? CSI_LCD_ERROR
               : recording == g_group.cfg.count ? CSI_LCD_OK
                                                 : CSI_LCD_WARN;
    if (alive == 1) {
      snprintf(st.state, sizeof(st.state), "REC ALONE");
    } else if (recording == g_group.cfg.count) {
      snprintf(st.state, sizeof(st.state), "REC %u/%u", recording, g_group.cfg.count);
    } else {
      format_nodes(missing, sizeof(missing), csi_group::member_mask(g_group.cfg) & ~m.recording);
      snprintf(st.state, sizeof(st.state), "REC %u/%u no %.6s", recording, g_group.cfg.count, missing);
    }
  } else if (alive < g_group.cfg.count) {
    st.level = CSI_LCD_WARN;
    const uint16_t gone = others_mask() & ~alive_mask();
    format_nodes(missing, sizeof(missing), gone);
    // いないのが仮の相手だけなら DUMMY を添える（故障と見間違えないように）
    const bool dummy = (gone & ~csi_group::dummy_mask(g_group.cfg)) == 0;
    snprintf(st.state, sizeof(st.state), dummy ? "%u/%u no %.5s DUMMY" : "%u/%u  no %.10s", alive,
             g_group.cfg.count, missing);
  } else {
    st.level = CSI_LCD_OK;
    snprintf(st.state, sizeof(st.state), "%u/%u OK", alive, g_group.cfg.count);
  }
  if (g_rec.rec != 0 && !g_joining && g_rows_started) {
    // 1 行目: グループの記録の経過時間と、印の数。この機が書いていなければ REC とは出さない
    const int64_t ms = esp_timer_get_time() / US_PER_MS - g_rec_from_ms;
    const bool writing = node_rec::state() == node_rec::Sd::RECORDING;
    char hms[16];
    csi_text::format_hms(hms, sizeof(hms), ms > 0 ? static_cast<uint32_t>(ms / 1000) : 0);
    snprintf(st.lines[0], sizeof(st.lines[0]), "%s %s", writing ? "REC" : "TIME", hms);
    if (writing) st.line_fg[0] = CSI_LCD_TEXT_RED;
    if (g_mark_count > 0) {
      snprintf(st.lines_right[0], sizeof(st.lines_right[0]), "MARK %lu", (unsigned long)g_mark_count);
    }
  } else {
    snprintf(st.lines[0], sizeof(st.lines[0]), "%02x:%02x:%02x:%02x:%02x:%02x", g_mac[0], g_mac[1],
             g_mac[2], g_mac[3], g_mac[4], g_mac[5]);
  }
  snprintf(st.lines[1], sizeof(st.lines[1]), "CH %u  %s  1/%u", g_channel,
           csi_group::role_name(g_group.role), g_step);
  snprintf(st.lines_right[1], sizeof(st.lines_right[1]), "%.1fdBm", g_tx_qdbm / QDBM_PER_DBM);
  snprintf(st.lines[2], sizeof(st.lines[2]), "send %.0f  recv %.0f Hz", send_hz, recv_hz);
  snprintf(st.lines[3], sizeof(st.lines[3]), "loss %.1f%%  drop %lu", loss_pct, (unsigned long)g_dropped);
  if (csi_text::format_sd(st.lines[4], sizeof(st.lines[4]), node_rec::view())) st.line_fg[4] = CSI_LCD_TEXT_RED;
  csi_lcd_format_uptime(st.lines[5], sizeof(st.lines[5]), millis());
  char iso[40];
  // 日時を知らない間は --:--（再起動で忘れる。csi-rx と同じ）
  const bool known = node_time::format_iso(iso, sizeof(iso));
  snprintf(st.state_right, sizeof(st.state_right), "%.5s", known ? iso + 11 : "--:--");
#if CSI_NODE_TEST
  static char s_shown[CSI_LCD_STATE_LEN + 1] = "";  // 試験用: 帯の文字が変わった時刻をシリアルで確かめる
  if (strcmp(s_shown, st.state) != 0) {
    strcpy(s_shown, st.state);
    note_printf("# lcd state=\"%s\"\n", st.state);
  }
  if (g_rec.rec != 0) {
    note_printf("# lcd line1=\"%s|%s\" line5=\"%s\"\n", st.lines[0], st.lines_right[0], st.lines[4]);
  }
#endif
  csi_lcd_post(st);
}

// この機の記録の状態・SD・印の表示が変わったら、または記録中の機が増えたら、すぐ画面に出す。
// 減ったときは 1 秒ごとの表示に任せる（合図が続けて欠けただけで、画面がちらつかないように）
static void refresh_lcd_if_changed() {
  struct Shown {
    bool rec, started, mark;
    node_rec::Sd sd;
    uint32_t recording;
  };
  static Shown s = {};
  Shown n = {};
  n.rec = g_rec.rec != 0;
  n.started = g_rows_started;
  n.mark = static_cast<int32_t>(g_mark_flash_until_ms - millis()) > 0;
  n.sd = node_rec::state();
  n.recording = group_masks().recording;
  const bool changed = n.rec != s.rec || n.started != s.started || n.mark != s.mark || n.sd != s.sd ||
                       (n.recording & ~s.recording) != 0;
  s = n;
  if (!changed) return;
  post_lcd(g_lcd_send_hz, g_lcd_recv_hz, g_lcd_loss_pct);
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
  static uint32_t s_sd_lost = 0;
  const uint32_t sd_lost = node_rec::counts().rows_lost;
  node_rec::report();
  if (node_rec::is_open()) {
    note_printf("# sdrows step=%u skipped=%lu queue_dropped=%lu window_lost=%lu\n", g_sd_step,
                (unsigned long)g_sd_skipped, (unsigned long)dropped, (unsigned long)g_window_lost);
  }
  if (g_open_sid != 0) write_ledger(g_group.cfg.node, g_group.boot, own_ledger());
  report_clock();
  uint32_t rx_us = 0;
  if (node_time::known() && rx_us_at(millis(), &rx_us)) {  // 受信時刻と日時の対応（記録どうしを大まかに揃える）
    note_printf("# clock rx_us=%lu unix_ms=%lld source=%s\n", (unsigned long)rx_us,
                (long long)node_time::unix_ms(), node_time::source_name());
  }
  adjust_step(dropped - s_dropped, sd_lost > s_sd_lost ? sd_lost - s_sd_lost : 0);
  s_sd_lost = sd_lost;
  post_lcd(send_hz, recv_hz, loss_pct);
  s_matched = matched;
  s_dropped = dropped;
  s_seq = seq;
}

// 合図を送り、届いた制御を処理する（loop と、SD のファイルの転送の間に呼ぶ）
static void send_hello_if_due() {
  static uint32_t s_hello_ms = 0;
  static node_rec::Sd s_sd = node_rec::Sd::NO_CARD;
  const uint32_t now = millis();
  const node_rec::Sd sd = node_rec::state();
  if (now - s_hello_ms < HELLO_INTERVAL_MS && g_burst == 0 && sd == s_sd) return;
  s_hello_ms = now;
  s_sd = sd;
  if (g_burst > 0) g_burst--;
  send_hello();
}

static void service_radio() {
  if (csi_boot::watchdog_on()) esp_task_wdt_reset();
  handle_ctrl();
  send_hello_if_due();
}

void loop() {
  static uint32_t s_report_ms = millis();
  delay(LOOP_DELAY_MS);
  poll_commands();
  handle_ctrl();
  poll_join();
  poll_clock();
  poll_session();
  poll_roster();
  node_rec::poll();
  poll_receipt();
  poll_marks();
  poll_windows(false);
  save_channel_if_complete();
  check_watchdog();
  save_seen_if_changed();
#if CSI_NODE_TEST
  poll_test();
#endif
  switch (g_buttons.poll()) {
    case csi_buttons::Action::A: command_start("button", false); break;
    case csi_buttons::Action::B: command_stop("button", false); break;
    case csi_buttons::Action::C_SHORT:
      command_mark(MARK_NOTE, MARK_DEFAULT_LABEL, "button", false);
      break;
    case csi_buttons::Action::BRIGHTNESS:
    case csi_buttons::Action::WAKE:
      note_printf("# lcd brightness=%u source=button\n", csi_lcd_brightness());
      break;
    case csi_buttons::Action::NONE: break;
  }
  send_hello_if_due();
  refresh_lcd_if_changed();
  const uint32_t now = millis();
  if (now - s_report_ms >= REPORT_INTERVAL_MS) {
    report(now - s_report_ms);
    s_report_ms = now;
  }
}
