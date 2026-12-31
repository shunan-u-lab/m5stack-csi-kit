// グループ（docs/decisions/0010）の決まりのうち、基板が無くても確かめられる部分。
//
// Arduino・ESP-IDF に頼らない（tests/test_group_core.py が PC の g++ でビルドして確かめる）。
// - GROUPSET の引数の解釈（parse）
// - 電波で届いた一覧を採るかの判定（take_roster）: 版が今より新しいときだけ
// - 流し直しを捨てる判定（fresh）: 送り元の「起動回数＋通し番号」が、覚えている値より新しいか
// - 保存を省く判定（keep・auto_step）: 連番が段（1・2・4・8）の倍数の行だけを残す
#pragma once

#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

namespace csi_group {

constexpr size_t MAC_LEN = 6;    // [byte]
constexpr size_t KEY_LEN = 16;   // 鍵の長さ [byte]（csi_auth::KEY_LEN と同じ。CsiGroup.h で確かめる）
constexpr uint8_t MAX_NODES = 16;  // 1 グループの上限 [台]（機番号は 1〜16）
constexpr uint8_t MAX_STEP = 8;    // 保存を省く段の最大（1/8 = 12.5 Hz）
constexpr uint32_t BOOT_INIT_MIN = 1700000000;  // 起動回数の初期値の下限（UNIX 秒。2023 年より前は誤り）

// グループの設定（NVS にこの並びで置く。並びを変えたら CONFIG_VERSION を上げる）
constexpr uint16_t CONFIG_VERSION = 1;
struct Config {
  uint16_t version = CONFIG_VERSION;
  uint16_t gid = 0;        // グループ番号（0 = 未登録）
  uint16_t roster = 0;     // 一覧の版
  uint8_t node = 0;        // 自分の機番号（1〜MAX_NODES）
  uint8_t count = 0;       // 登録した機の数（自分を含む）
  uint8_t macs[MAX_NODES][MAC_LEN] = {};  // 機番号 - 1 の位置に MAC（全部 0 = いない）
};

inline bool is_zero_mac(const uint8_t mac[MAC_LEN]) {
  for (size_t i = 0; i < MAC_LEN; i++) {
    if (mac[i] != 0) return false;
  }
  return true;
}

inline int hex_digit(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  if (c >= 'A' && c <= 'F') return c - 'A' + 10;
  return -1;
}

// 16 進（ちょうど 2 × len 文字）を out にする。形が違えば false。
inline bool parse_hex(const char *hex, uint8_t *out, size_t len) {
  if (hex == nullptr || strlen(hex) != len * 2) return false;
  for (size_t i = 0; i < len; i++) {
    const int hi = hex_digit(hex[2 * i]);
    const int lo = hex_digit(hex[2 * i + 1]);
    if (hi < 0 || lo < 0) return false;
    out[i] = static_cast<uint8_t>(hi << 4 | lo);
  }
  return true;
}

// 10 進の数（前後に余分な文字があれば false）。
inline bool parse_uint(const char *text, unsigned long min, unsigned long max, unsigned long *out) {
  if (text == nullptr || *text < '0' || *text > '9') return false;
  char *end = nullptr;
  const unsigned long v = strtoul(text, &end, 10);
  if (*end != '\0' || v < min || v > max) return false;
  *out = v;
  return true;
}

// 区切り文字 sep までを切り出し、*rest を次の頭に進める（無ければ nullptr）。arg は書き換わる。
inline char *next_token(char **rest, char sep) {
  char *start = *rest;
  if (start == nullptr) return nullptr;
  while (*start == sep) start++;
  if (*start == '\0') {
    *rest = nullptr;
    return nullptr;
  }
  char *p = start;
  while (*p != '\0' && *p != sep) p++;
  *rest = *p == '\0' ? nullptr : p + 1;
  *p = '\0';
  return start;
}

// 「機番号=MAC,…」を読み、cfg の一覧と台数に入れる。成功なら nullptr、失敗なら理由。members は書き換わる。
inline const char *parse_members(char *members, Config *cfg) {
  unsigned long v = 0;
  for (char *item = next_token(&members, ','); item != nullptr; item = next_token(&members, ',')) {
    char *mac_hex = item;
    const char *n_text = next_token(&mac_hex, '=');
    if (!parse_uint(n_text, 1, MAX_NODES, &v)) return "bad_members";
    uint8_t mac[MAC_LEN] = {};
    if (!parse_hex(mac_hex, mac, MAC_LEN) || is_zero_mac(mac)) return "bad_members";
    for (size_t i = 0; i < MAX_NODES; i++) {  // 同じ機番号・同じ MAC の重なり
      if (memcmp(cfg->macs[i], mac, MAC_LEN) == 0) return "duplicate";
    }
    if (!is_zero_mac(cfg->macs[v - 1])) return "duplicate";
    memcpy(cfg->macs[v - 1], mac, MAC_LEN);
    cfg->count++;
  }
  return cfg->count < 2 ? "bad_members" : nullptr;  // 1 台ではグループにならない
}

// GROUPSET の引数を読む: <グループ番号 16 進 4 桁> <自分の機番号> <一覧の版> <機番号=MAC,…> <起動回数の初期値> <鍵>。
// 自分の機番号の MAC が own_mac と一致することも確かめる（別の基板に送ったのを見つける）。
// 成功なら nullptr、失敗なら理由（引数の中身は理由に含めない）。arg は書き換わる。
inline const char *parse(char *arg, const uint8_t own_mac[MAC_LEN], Config *cfg,
                         uint32_t *boot_init, uint8_t key[KEY_LEN]) {
  char *rest = arg;
  const char *gid_hex = next_token(&rest, ' ');
  const char *node_text = next_token(&rest, ' ');
  const char *roster_text = next_token(&rest, ' ');
  char *members = next_token(&rest, ' ');
  const char *boot_text = next_token(&rest, ' ');
  const char *key_hex = next_token(&rest, ' ');
  if (key_hex == nullptr || next_token(&rest, ' ') != nullptr) return "bad_args";
  Config c;
  uint8_t gid[2] = {};
  if (!parse_hex(gid_hex, gid, sizeof(gid))) return "bad_gid";
  c.gid = static_cast<uint16_t>(gid[0] << 8 | gid[1]);
  if (c.gid == 0) return "bad_gid";
  unsigned long v = 0;
  if (!parse_uint(node_text, 1, MAX_NODES, &v)) return "bad_node";
  c.node = static_cast<uint8_t>(v);
  if (!parse_uint(roster_text, 1, 0xFFFF, &v)) return "bad_roster";
  c.roster = static_cast<uint16_t>(v);
  const char *members_reason = parse_members(members, &c);
  if (members_reason != nullptr) return members_reason;
  if (memcmp(c.macs[c.node - 1], own_mac, MAC_LEN) != 0) return "not_me";
  if (!parse_uint(boot_text, BOOT_INIT_MIN, 0xFFFFFFFEul, &v)) return "bad_boot";
  if (!parse_hex(key_hex, key, KEY_LEN)) return "bad_key";
  *boot_init = static_cast<uint32_t>(v);
  *cfg = c;
  return nullptr;
}

// MAC の機番号（一覧に無ければ 0）。
inline uint8_t node_of(const Config &cfg, const uint8_t mac[MAC_LEN]) {
  for (uint8_t i = 0; i < MAX_NODES; i++) {
    if (memcmp(cfg.macs[i], mac, MAC_LEN) == 0) return is_zero_mac(mac) ? 0 : i + 1;
  }
  return 0;
}

// 登録された機の集まり（ビット n - 1 = 機番号 n）。
inline uint16_t member_mask(const Config &cfg) {
  uint16_t mask = 0;
  for (uint8_t i = 0; i < MAX_NODES; i++) {
    if (!is_zero_mac(cfg.macs[i])) mask |= static_cast<uint16_t>(1u << i);
  }
  return mask;
}

// 仮の相手（1 台だけのグループに csikit が付ける、実在しない機）の MAC の先頭。
// src/csikit/group.py の DUMMY_PREFIX と同じ値にする
constexpr uint8_t DUMMY_PREFIX[MAC_LEN - 1] = {0x02, 0xff, 0xff, 0xff, 0xff};

// 仮の相手の集まり（ビット n - 1 = 機番号 n）。
inline uint16_t dummy_mask(const Config &cfg) {
  uint16_t mask = 0;
  for (uint8_t i = 0; i < MAX_NODES; i++) {
    if (memcmp(cfg.macs[i], DUMMY_PREFIX, sizeof(DUMMY_PREFIX)) == 0) mask |= static_cast<uint16_t>(1u << i);
  }
  return mask;
}

// ROSTER の引数を読む: <一覧の版> <機番号=MAC,…>。成功なら nullptr、失敗なら理由。arg は書き換わる。
inline const char *parse_roster(char *arg, Config *cfg) {
  char *rest = arg;
  const char *roster_text = next_token(&rest, ' ');
  char *members = next_token(&rest, ' ');
  if (members == nullptr || next_token(&rest, ' ') != nullptr) return "bad_args";
  Config c;
  unsigned long v = 0;
  if (!parse_uint(roster_text, 1, 0xFFFF, &v)) return "bad_roster";
  c.roster = static_cast<uint16_t>(v);
  const char *reason = parse_members(members, &c);
  if (reason != nullptr) return reason;
  *cfg = c;
  return nullptr;
}

// 新しい一覧（want の roster・macs）を採るか。採るなら out に、自分の設定として置ける形で入れる。
enum class Take : uint8_t {
  OLD,     // 版が今と同じか古い（流し直しを含む）
  BAD,     // 形が違う（2 台未満・同じ MAC の重なり）
  UPDATE,  // 採る
  LEAVE,   // 採る。自分が一覧から外れたので、登録を消して抜ける
};
inline Take take_roster(const Config &now, const Config &want, const uint8_t own_mac[MAC_LEN], Config *out) {
  if (want.roster <= now.roster) return Take::OLD;
  Config c = now;
  c.roster = want.roster;
  c.count = 0;
  memcpy(c.macs, want.macs, sizeof(c.macs));
  for (size_t i = 0; i < MAX_NODES; i++) {
    if (is_zero_mac(c.macs[i])) continue;
    c.count++;
    for (size_t j = 0; j < i; j++) {
      if (memcmp(c.macs[i], c.macs[j], MAC_LEN) == 0) return Take::BAD;
    }
  }
  if (c.count < 2) return Take::BAD;
  const uint8_t me = node_of(c, own_mac);
  if (me != 0) c.node = me;
  *out = c;
  return me != 0 ? Take::UPDATE : Take::LEAVE;
}

// 一覧の要約（8 bit）。版が同じなのに中身の違う機を見つけるため、合図に載せる。
inline uint8_t roster_digest(const Config &cfg) {
  uint32_t h = 2166136261u;  // FNV-1a
  for (size_t i = 0; i < MAX_NODES; i++) {
    for (size_t j = 0; j < MAC_LEN; j++) h = (h ^ cfg.macs[i][j]) * 16777619u;
  }
  return static_cast<uint8_t>(h ^ (h >> 8) ^ (h >> 16) ^ (h >> 24));
}

// 送り元ごとに覚える、最後に受け付けた制御パケットの番号。
struct Last {
  uint32_t boot = 0;  // 起動回数
  uint32_t ctr = 0;   // その起動の中の通し番号（1〜）
};

// 覚えている番号より新しいか（同じ・古いものは流し直しとして捨てる）。
inline bool fresh(const Last &last, uint32_t boot, uint32_t ctr) {
  if (boot != last.boot) return boot > last.boot;
  return ctr > last.ctr;
}

// 1・2・4・8 のどれか。
inline bool valid_step(uint32_t step) { return step == 1 || step == 2 || step == 4 || step == 8; }

// 連番 seq の行を残すか（段 step の倍数だけ残す。段の違う機どうしでも同じ電波の行が必ず残る）。
inline bool keep(uint32_t seq, uint8_t step) { return (seq & (step - 1u)) == 0; }

// 1 秒に届く数（送る機 × 送る回数）が rows_max 行/秒に収まる段。収まらなければ最大の段。
inline uint8_t auto_step(uint32_t senders, uint32_t rate_hz, uint32_t rows_max) {
  uint8_t step = 1;
  while (step < MAX_STEP && senders * rate_hz > rows_max * step) step *= 2;
  return step;
}

// 仲間が 1 台も見えない機が、k 回目に探すチャンネル（ch11 → 1〜13 を 1 つずつ → 前に全機が揃った所、の繰り返し）。
inline uint8_t search_channel(uint32_t k, uint8_t home, uint8_t last, uint8_t min, uint8_t max) {
  if (k % 3 == 0) return home;
  if (k % 3 == 2) return last;
  return static_cast<uint8_t>(min + (k / 3) % (max - min + 1u));
}

}  // namespace csi_group
