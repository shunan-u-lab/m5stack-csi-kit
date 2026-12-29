// 全機共通の時計（docs/decisions/0010 の 5・8・9）の決まり。Arduino・ESP-IDF に頼らない
// （tests/test_clock_core.py が PC の g++ でビルドし、時計のずれた数台を動かして確かめる）。
//
// 時計は「この機の時刻 + offset」。offset は 2 段階で合わせる。
// 1. 署名つきの合図（hello）: どの時計に合わせるかを決め、数 ms の精度で合わせる
// 2. CSI 用の電波（sample）: 元にしている機が「前の 1 発を送り終えた時刻」を載せるので、
//    その 1 発を受けた時刻と比べる。署名が無いので、1 から大きく外れた値は使わない
#pragma once

#include <stddef.h>
#include <stdint.h>

namespace csi_clock {

constexpr uint8_t MAX_NODES = 16;
constexpr uint8_t HOP_NONE = 255;           // 元にする機がいない
constexpr uint8_t MAX_HOP = 4;              // 基準の機から何台を経てよいか。合わせ終えていない機もこの値を名乗る
constexpr int64_t LISTEN_US = 2500000;      // 起動してから、自分の時計を始めるまで聞く時間 [us]
constexpr int64_t LOST_US = 3000000;        // 合図がこれだけ途絶えたら、元にしている機を見失った [us]
constexpr int64_t SAME_AGE_US = 5000000;    // 始まりの差がこれ以内なら、同時に始まったとみなす [us]
constexpr int64_t REF_LOST_US = 6000000;    // 基準の機の消息がこれより古い機には合わせない [us]（中継のたびに最大約 1 秒古くなる）
constexpr int64_t AGE_UNIT_US = 100000;     // 消息の古さを合図で伝える単位 [us]
constexpr uint8_t REF_NONE = 255;           // 基準の機を知らない
constexpr int64_t STEP_US = 20000;          // 合図とこれ以上ずれていたら合わせ直す・電波の値を使わない [us]
constexpr uint8_t STEP_COUNT = 2;           // 合わせ直すまでに、続けてずれる回数（1 回だけの遅れでは動かさない）
constexpr int64_t ROUND_US = 10000;         // 一巡の長さ [us]（100 Hz。全機が 1 発ずつ送る）
constexpr int64_t REWIND_US = 50000;        // 次の番がこれより先なら、時計が大きく戻った [us]
constexpr uint32_t FAST_WINDOWS = 4;        // 合わせ始めの、ずれをそのまま直す回数
constexpr int32_t SLOW_GAIN = 4;            // その後は、ずれの 1/4 ずつ直す（電波ごとの揺れに引きずられない）
constexpr size_t TS_SECONDS = 10;           // 受信時刻の換算に使う、最小値を取る幅 [秒]
constexpr int32_t TS_JUMP_US = 5000;        // 換算値がこれ以上変わったら、無線の時計が数え直した [us]
constexpr size_t WINDOW = 33;               // 1 回の補正に使う電波の数（奇数。中央値を取る）

struct Beacon {        // 合図で伝える時計
  uint32_t clock = 0;  // 時計の番号（0 = まだ無い）。下の 8 bit は、始めた機の番号
  uint8_t hop = HOP_NONE;  // 基準の機なら 0
  uint8_t ref = REF_NONE;  // 基準の機の番号
  uint8_t ref_age = 255;   // 基準の機の消息の古さ [AGE_UNIT_US]
  bool rec = false;    // 記録中か
  int64_t mesh_us = 0;
};

enum class Event : uint8_t { NONE, START, ADOPT, STEP, TAKEOVER, FOREIGN };

// a を b より優先するか。記録中 → 先に動いていた → 始めた機の番号が小さい → 番号 の順
inline bool prefer(const Beacon &a, const Beacon &b) {
  if (a.rec != b.rec) return a.rec;
  const int64_t older = a.mesh_us - b.mesh_us;
  if (older > SAME_AGE_US || older < -SAME_AGE_US) return older > 0;
  const uint8_t oa = static_cast<uint8_t>(a.clock), ob = static_cast<uint8_t>(b.clock);
  return oa != ob ? oa < ob : a.clock < b.clock;
}

// 一巡の中で、この機が送る時刻 [us]。rank = 自分より番号の小さい機の数、count = 全機の数
inline int64_t slot_offset(uint8_t rank, uint8_t count) {
  return count == 0 ? 0 : rank * (ROUND_US / count);
}

// 次に送る一巡の番号。last（最後に送った番号。無ければ -1）と同じ番号では二度と送らない
inline int64_t next_round(int64_t mesh_us, int64_t offset, int64_t last) {
  const int64_t since = mesh_us - offset;
  const int64_t r = since < 0 ? 0 : since / ROUND_US + 1;
  return r > last ? r : last + 1;
}

// esp_timer と受信時刻（rx_us）の差。測るたびに処理の遅れが足されるので、直近の最小値を使う。
// 2 つは同じ水晶で進むので、差は一定のはず
class TimestampOffset {
 public:
  // 測った差 d を足し、最小の差からの遅れ [us] を返す
  uint32_t add(uint32_t d) {
    if (!known_ || static_cast<int32_t>(d - best_) < 0) best_ = d;
    if (!any_ || static_cast<int32_t>(d - slot_[at_]) < 0) slot_[at_] = d;
    known_ = any_ = true;
    return d - best_;
  }
  // 1 秒ごと
  void tick() {
    if (!any_) return;  // 何も受けていない 1 秒は、数えない
    if (static_cast<int32_t>(slot_[at_] - best_) > TS_JUMP_US) {
      const uint32_t now = slot_[at_];
      n_ = at_ = 0;
      slot_[0] = now;
    }
    if (n_ < TS_SECONDS) n_++;
    best_ = slot_[at_];
    for (size_t i = 0; i < n_; i++) {
      if (static_cast<int32_t>(slot_[i] - best_) < 0) best_ = slot_[i];
    }
    at_ = (at_ + 1) % TS_SECONDS;
    any_ = false;
  }
  bool known() const { return known_; }
  uint32_t value() const { return best_; }

 private:
  uint32_t slot_[TS_SECONDS] = {};
  uint32_t best_ = 0;
  size_t n_ = 0;
  size_t at_ = 0;
  bool any_ = false;
  bool known_ = false;
};

class MeshClock {
 public:
  void begin(uint8_t node, int64_t now) {
    node_ = node;
    born_ = now;
  }
  bool ready() const { return clock_ != 0; }
  bool locked() const { return clock_ != 0 && (hop_ == 0 || windows_ > 0); }  // 電波で合わせ終えた
  int64_t mesh(int64_t now) const { return now + offset_; }
  uint32_t clock() const { return clock_; }
  uint8_t hop() const { return hop_; }
  uint8_t source() const { return source_; }
  // 他の機に伝える hop。大まかにしか合っていない間は MAX_HOP を名乗り、元にさせない
  uint8_t shown_hop() const { return hop_ < MAX_HOP && !locked() ? MAX_HOP : hop_; }
  int32_t last_adjust_us() const { return adjust_; }
  uint32_t windows() const { return windows_; }

  Beacon beacon(int64_t now, bool rec) const {
    Beacon b;
    b.clock = clock_;
    b.hop = shown_hop();
    b.ref = ref_;
    const int64_t age = hop_ == 0 ? 0 : (now - ref_at_) / AGE_UNIT_US;
    b.ref_age = age < 0 ? 0 : age > 255 ? 255 : static_cast<uint8_t>(age);
    b.rec = rec;
    b.mesh_us = mesh(now);
    return b;
  }

  // 署名を確かめた合図を受けた
  Event hello(uint8_t node, const Beacon &b, int64_t now, bool rec) {
    if (node == 0 || node > MAX_NODES || node == node_) return Event::NONE;
    if (b.clock == 0 || b.clock != clock_) seen_[node - 1] = usable_[node - 1] = false;
    if (b.clock == 0) {  // 起動したばかりの機。元にしていた機なら、待たずに次を探す
      if (node == source_) lose_source();
      return Event::NONE;
    }
    other_at_ = now;
    other_ = true;
    if (clock_ == 0) return follow(node, b, now, Event::ADOPT);
    if (b.clock != clock_) {
      if (node == source_) lose_source();
      if (rec) return Event::FOREIGN;  // 記録中は乗り換えない（時刻が飛ぶ）
      return prefer(b, beacon(now, rec)) ? follow(node, b, now, Event::ADOPT) : Event::NONE;
    }
    heard_[node - 1] = now;
    seen_[node - 1] = b.hop != MAX_HOP;  // 合わせ終えていない機には、基準を引き継がせない
    // 合わせてよい相手か。基準の消息が古い機（基準が止まった後、互いに合わせ合うのを防ぐ）と、
    // この機を基準にしている機には合わせない
    const int64_t ref_at = now - b.ref_age * AGE_UNIT_US;
    const bool usable = b.hop < MAX_HOP && b.ref != node_ && b.ref_age * AGE_UNIT_US < REF_LOST_US;
    usable_[node - 1] = usable;
    if (!usable) {
      if (node == source_) lose_source();
      return Event::NONE;
    }
    if (node == source_) {
      hop_ = b.hop + 1;
      ref_ = b.ref;
      ref_at_ = ref_at;
      source_at_ = now;
      const int64_t diff = b.mesh_us - mesh(now);
      if (diff < STEP_US && diff > -STEP_US) {
        off_count_ = 0;
        return Event::NONE;
      }
      if (++off_count_ < STEP_COUNT) return Event::NONE;
      return follow(node, b, now, Event::STEP);
    }
    // 基準の機が 2 台いれば番号の小さい方（間に別の機がいてもよい）。同じ基準なら、より近い機に乗り換える
    if (b.ref < ref_ || (b.ref == ref_ && b.hop + 1 < hop_)) {
      const int64_t diff = b.mesh_us - mesh(now);
      if (diff >= STEP_US || diff <= -STEP_US) return follow(node, b, now, Event::STEP);
      source_ = node;
      hop_ = b.hop + 1;
      ref_ = b.ref;
      ref_at_ = ref_at;
      source_at_ = now;
      count_ = 0;
      off_count_ = 0;
    }
    return Event::NONE;
  }

  // 元にしている機の電波: その機の時計で mesh_us に送り終えた 1 発を、この機の時刻 local_us に受けた
  // hop はその機が電波に載せた値。元の機が再起動すると、合図が来る前に、合っていない時計の電波が届く
  bool sample(uint8_t node, uint32_t clock, uint8_t hop, int64_t mesh_us, int64_t local_us) {
    if (node != source_ || source_ == 0 || clock != clock_ || hop >= hop_ || hop >= MAX_HOP) return false;
    const int64_t d = mesh_us - mesh(local_us);
    if (d >= STEP_US || d <= -STEP_US) return false;
    size_t i = count_++;
    for (; i > 0 && diff_[i - 1] > d; i--) diff_[i] = diff_[i - 1];  // 並べながら足す
    diff_[i] = static_cast<int32_t>(d);
    if (count_ < WINDOW) return false;
    adjust_ = windows_ < FAST_WINDOWS ? diff_[WINDOW / 2] : diff_[WINDOW / 2] / SLOW_GAIN;
    offset_ += adjust_;
    count_ = 0;
    windows_++;
    return true;
  }

  // 1 回の loop ごとに呼ぶ。random は自分の時計を始めるときの番号の元
  Event poll(int64_t now, uint32_t random) {
    if (node_ == 0) return Event::NONE;
    if (clock_ == 0) {
      if (now - born_ < LISTEN_US) return Event::NONE;
      if (other_ && now - other_at_ < LOST_US) return Event::NONE;  // 引き継ぎの途中の仲間を待つ
      clock_ = (random << 8) | node_;
      offset_ = -now;
      hop_ = 0;
      ref_ = node_;
      return Event::START;
    }
    if (hop_ == 0) return Event::NONE;
    if (source_ != 0) {
      if (now - source_at_ < LOST_US && now - ref_at_ < REF_LOST_US) return Event::NONE;
      lose_source();
    }
    // 基準の消息を知る機が届いているなら、次の合図でその機に合わせる（hello）
    for (uint8_t n = 1; n <= MAX_NODES; n++) {
      if (usable_[n - 1] && now - heard_[n - 1] < LOST_US) return Event::NONE;
    }
    // 元にする機がいない: 同じ時計の機のうち自分の番号が最も小さければ、今の値のまま引き継ぐ
    for (uint8_t n = 1; n < node_; n++) {
      if (seen_[n - 1] && now - heard_[n - 1] < LOST_US) return Event::NONE;
    }
    hop_ = 0;
    ref_ = node_;
    return Event::TAKEOVER;
  }

 private:
  void lose_source() {
    source_ = 0;
    hop_ = HOP_NONE;
    ref_ = REF_NONE;
    count_ = 0;
  }

  Event follow(uint8_t node, const Beacon &b, int64_t now, Event ev) {
    if (b.hop >= MAX_HOP) return Event::NONE;
    if (b.clock != clock_) {
      for (bool &s : seen_) s = false;
      for (bool &u : usable_) u = false;
    }
    clock_ = b.clock;
    offset_ = b.mesh_us - now;
    hop_ = b.hop + 1;
    ref_ = b.ref;
    ref_at_ = now - b.ref_age * AGE_UNIT_US;
    source_ = node;
    source_at_ = now;
    heard_[node - 1] = now;
    seen_[node - 1] = usable_[node - 1] = true;
    count_ = 0;
    off_count_ = 0;
    windows_ = 0;
    return ev;
  }

  int64_t born_ = 0;
  int64_t offset_ = 0;
  int64_t source_at_ = 0;  // 元にしている機の合図を最後に聞いた時刻 [us]
  int64_t heard_[MAX_NODES] = {};
  int64_t other_at_ = 0;  // どれかの時計の合図を最後に聞いた時刻 [us]
  bool other_ = false;
  bool seen_[MAX_NODES] = {};
  bool usable_[MAX_NODES] = {};  // 合わせてよい相手か（最後の合図で判断）
  int64_t ref_at_ = 0;           // 基準の機が生きていたと分かっている、最も新しい時刻 [us]
  uint8_t ref_ = REF_NONE;
  int32_t diff_[WINDOW] = {};
  size_t count_ = 0;
  uint32_t clock_ = 0;
  uint32_t windows_ = 0;
  int32_t adjust_ = 0;
  uint8_t node_ = 0;
  uint8_t hop_ = HOP_NONE;
  uint8_t source_ = 0;
  uint8_t off_count_ = 0;
};

}  // namespace csi_clock
