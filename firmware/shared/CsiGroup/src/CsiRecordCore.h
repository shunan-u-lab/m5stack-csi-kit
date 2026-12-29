// 記録の共有（docs/decisions/0010 の 4〜7）の決まりのうち、基板が無くても確かめられる部分。
//
// Arduino・ESP-IDF に頼らない（tests/test_record_core.py が PC の g++ でビルドして確かめる）。
// - 記録の状態（RecState）のどちらを採るか（newer）
// - SD に書く詰めた形式（BlockBuilder）。読み手は src/csikit/packed.py
// - 受信の一覧（RxWindow）: どの機の何番目を受けたかを、1 発 1 ビットで残す
#pragma once

#include <stddef.h>
#include <stdint.h>
#include <string.h>

namespace csi_rec {

// ---- 記録の状態 ---------------------------------------------------------------

// 全機が 1 秒ごとの合図に載せて配る。NVS にも残し、再起動した機が続きから始める
struct RecState {
  uint32_t epoch = 0;  // 開始・停止のたびに 1 進む（0 = まだ一度も無い）
  uint32_t sid = 0;    // セッション番号（開始した機が作る乱数。停止の後も、止めた記録の番号を残す）
  uint8_t rec = 0;     // 1 = 記録中
  uint8_t by = 0;      // 操作した機番号
};

// a が b より新しいか（採るべきか）。epoch の大きい方、同じなら機番号の小さい方。
inline bool newer(const RecState &a, const RecState &b) {
  if (a.epoch != b.epoch) return a.epoch > b.epoch;
  return a.epoch != 0 && a.by != 0 && a.by < b.by;
}

// ---- 検査値 -------------------------------------------------------------------

// CRC-16/CCITT-FALSE（Python の binascii.crc_hqx(data, 0xFFFF) と同じ値）
inline uint16_t crc16(const uint8_t *data, size_t len) {
  static const uint16_t NIBBLE[16] = {0x0000, 0x1021, 0x2042, 0x3063, 0x4084, 0x50a5, 0x60c6, 0x70e7,
                                      0x8108, 0x9129, 0xa14a, 0xb16b, 0xc18c, 0xd1ad, 0xe1ce, 0xf1ef};
  uint16_t crc = 0xFFFF;
  for (size_t i = 0; i < len; i++) {
    crc = static_cast<uint16_t>((crc << 4) ^ NIBBLE[(crc >> 12) ^ (data[i] >> 4)]);
    crc = static_cast<uint16_t>((crc << 4) ^ NIBBLE[(crc >> 12) ^ (data[i] & 0x0F)]);
  }
  return crc;
}

// ---- 詰めた形式（.csb） ---------------------------------------------------------
// ファイルはブロックの並び。ブロック = 見出し（32 バイト）＋記録の並び。記録は CSI の行か、# の行。
// 途中が壊れても、次のブロックの目印（magic と見出しの検査値）から読み直せる。

constexpr uint32_t BLOCK_MAGIC = 0x42495343;  // "CSIB"（リトルエンディアン）
constexpr uint8_t BLOCK_VERSION = 2;  // 1 = 一巡の番号（round）が無い（段階 3-1 まで）
constexpr size_t BLOCK_MAX = 4096;  // 見出しを含む上限 [byte]
constexpr size_t ROW_CSI_BYTES = 128;  // HT-LTF 64 サブキャリア × [虚部, 実部]
constexpr size_t TEXT_MAX = 1024;      // # の行の上限 [byte]
constexpr uint8_t REC_ROW = 1;
constexpr uint8_t REC_TEXT = 2;
constexpr uint8_t FLAG_FIRST_WORD_INVALID = 1;
constexpr uint8_t FLAG_SEQ_KNOWN = 2;
constexpr uint8_t FLAG_ROUND_KNOWN = 4;  // 送った機と同じ時計で動いていた

// 毎行ほぼ同じ値。変わったら新しいブロックにする
struct __attribute__((packed)) Radio {
  uint8_t channel;
  uint8_t secondary;
  uint8_t sig_mode;
  uint8_t mcs;
  uint8_t cwb;
  uint8_t stbc;
  uint8_t sgi;
};

struct __attribute__((packed)) BlockHeader {
  uint32_t magic;
  uint8_t version;
  uint8_t node;          // 受けた機
  uint16_t payload_len;  // 見出しの後ろの長さ [byte]
  uint32_t sid;
  uint32_t boot;         // 受けた機の起動回数
  uint32_t block_no;     // 記録を開いてからの通し番号（飛んでいれば、失ったブロックがある）
  Radio radio;
  uint8_t reserved;
  uint16_t rows;         // CSI の行の数
  uint16_t crc;          // ここまでの検査値
};
static_assert(sizeof(BlockHeader) == 32, "BlockHeader");

struct __attribute__((packed)) Row {
  uint8_t type;  // REC_ROW
  uint8_t tx;    // 送った機番号
  int8_t rssi_dbm;
  int8_t noise_floor_dbm;
  uint8_t flags;
  uint32_t rx_us;
  uint32_t tx_boot;  // 送った機の起動回数
  uint32_t seq;
  uint32_t round;    // 一巡の番号（全機共通。10 ms ごとに 1 進む）
  int8_t csi[ROW_CSI_BYTES];
  uint16_t crc;
};
static_assert(sizeof(Row) == 151, "Row");
constexpr size_t TEXT_OVERHEAD = 5;  // 種類 1 + 長さ 2 + 検査値 2 [byte]

class BlockBuilder {
 public:
  void begin(uint32_t sid, uint32_t boot, uint8_t node) {
    sid_ = sid;
    boot_ = boot;
    node_ = node;
    block_no_ = 0;
    clear();
  }
  bool empty() const { return len_ == 0; }
  uint16_t rows() const { return rows_; }

  // 入ればブロックに足して true。入らない・電波の設定が変わったときは false（finish して書き出してから、もう一度）
  bool add_row(Row row, const Radio &radio) {
    if (sizeof(BlockHeader) + len_ + sizeof(Row) > BLOCK_MAX) return false;
    if (rows_ > 0 && memcmp(&radio, &radio_, sizeof(radio)) != 0) return false;
    radio_ = radio;
    row.type = REC_ROW;
    row.crc = crc16(reinterpret_cast<const uint8_t *>(&row), sizeof(row) - sizeof(row.crc));
    memcpy(payload() + len_, &row, sizeof(row));
    len_ += sizeof(row);
    rows_++;
    return true;
  }

  // # の行（改行は含めない）。長すぎる分は切る。入らなければ false
  bool add_text(const char *text, size_t n) {
    if (n > TEXT_MAX) n = TEXT_MAX;
    if (sizeof(BlockHeader) + len_ + n + TEXT_OVERHEAD > BLOCK_MAX) return false;
    uint8_t *p = payload() + len_;
    p[0] = REC_TEXT;
    p[1] = static_cast<uint8_t>(n);
    p[2] = static_cast<uint8_t>(n >> 8);
    memcpy(p + 3, text, n);
    const uint16_t crc = crc16(p, n + 3);
    p[n + 3] = static_cast<uint8_t>(crc);
    p[n + 4] = static_cast<uint8_t>(crc >> 8);
    len_ += n + TEXT_OVERHEAD;
    return true;
  }

  // 見出しを付ける。data() から戻り値の長さを書き出したら clear() を呼ぶ
  size_t finish() {
    BlockHeader h = {BLOCK_MAGIC, BLOCK_VERSION, node_, static_cast<uint16_t>(len_), sid_, boot_,
                     block_no_, radio_, 0, rows_, 0};
    h.crc = crc16(reinterpret_cast<const uint8_t *>(&h), sizeof(h) - sizeof(h.crc));
    memcpy(buf_, &h, sizeof(h));
    block_no_++;
    return sizeof(h) + len_;
  }
  const uint8_t *data() const { return buf_; }
  void clear() {
    len_ = 0;
    rows_ = 0;
    radio_ = Radio();
  }

 private:
  uint8_t *payload() { return buf_ + sizeof(BlockHeader); }
  uint8_t buf_[BLOCK_MAX] = {};
  size_t len_ = 0;  // 見出しを除く長さ [byte]
  uint32_t sid_ = 0;
  uint32_t boot_ = 0;
  uint32_t block_no_ = 0;
  Radio radio_ = {};
  uint16_t rows_ = 0;
  uint8_t node_ = 0;
};

// ---- 受信の一覧 ----------------------------------------------------------------

constexpr uint32_t WINDOW_LEN = 128;  // 1 行に並べる連番の数（100 Hz で 1.28 秒分）
struct RxWindow {
  uint32_t boot = 0;  // 送った機の起動回数
  uint32_t base = 0;  // 先頭の連番（WINDOW_LEN の倍数）
  uint8_t n = 0;      // 立っているビットの数（0 = 空）
  uint8_t bits[WINDOW_LEN / 8] = {};  // 連番 base + i を受けたら bits[i / 8] のビット i % 8
};

// 受けた連番を足す。区切りをまたいだら、それまでの分を *done に写して true
inline bool window_add(RxWindow &w, uint32_t boot, uint32_t seq, RxWindow *done) {
  const uint32_t base = seq - seq % WINDOW_LEN;
  bool full = false;
  if (w.n > 0 && (w.boot != boot || w.base != base)) {
    *done = w;
    full = true;
    w = RxWindow();
  }
  w.boot = boot;
  w.base = base;
  const uint32_t i = seq - base;
  const uint8_t bit = static_cast<uint8_t>(1u << (i % 8));
  if ((w.bits[i / 8] & bit) == 0) {
    w.bits[i / 8] |= bit;
    w.n++;
  }
  return full;
}

}  // namespace csi_rec
