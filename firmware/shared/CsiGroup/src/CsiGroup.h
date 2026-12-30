// グループの設定（番号・機番号・MAC の一覧・鍵・起動回数・役割）を NVS に置く（docs/decisions/0010 の 3）。
//
//   GROUPSET <グループ番号> <機番号> <一覧の版> <機番号=MAC,…> <起動回数の初期値> <鍵>   置いて再起動する
//   GROUPCLEAR                                                                        消して再起動する
//
// - 鍵は応答・液晶・ログに出さない（1 対 1 の組 CsiPair と同じ扱い）
// - 起動回数は、電波を出す前に「読む → 1 を足して書く → 読み戻して確かめる」。できなければグループに
//   加わらない（番号が重なると、他の機が正しい命令を「古い」と捨て、記録の突き合わせも壊れるため）
// - 他の機の起動回数（最後に受け付けた値）も覚え、自分が再起動しても前の起動の命令は通さない
// - 読めない・形が違うときは未登録として扱う（失敗時は安全側）
#pragma once

#include <Arduino.h>
#include <Preferences.h>

#include <CsiAuth.h>

#include "CsiGroupCore.h"
#include "CsiRecordCore.h"

namespace csi_group {

static_assert(KEY_LEN == csi_auth::KEY_LEN, "鍵の長さは CsiAuth と同じ");

constexpr const char *NVS_NS = "csi_group";  // 1 対 1 の組（csi_pair）・他の設定と分ける
constexpr const char *PREF_CFG = "cfg";
constexpr const char *PREF_KEY = "key";
constexpr const char *PREF_BOOT = "boot";    // 起動回数（登録のときの UNIX 秒から数える）
constexpr const char *PREF_BOOT0 = "boot0";  // その初期値（「登録してから何回目」の表示に使う）
constexpr const char *PREF_ROLE = "role";
constexpr const char *PREF_SEEN = "seen";    // 機番号ごとの、最後に受け付けた起動回数
constexpr const char *PREF_CH = "ch";        // 最後に全機が揃ったチャンネル（無ければ 0）
constexpr const char *PREF_REC = "rec";      // 記録の状態（csi_rec::RecState。再起動した機が続きから始める）
constexpr uint32_t REBOOT_DELAY_MS = 50;     // 応答を出し切ってから再起動するまで [ms]

enum Role : uint8_t { ROLE_TX = 1, ROLE_RX = 2, ROLE_BOTH = 3 };

struct State {
  Config cfg;
  uint8_t key[KEY_LEN] = {};
  uint32_t boot = 0;           // 今回の起動回数
  uint32_t boot0 = 0;          // 登録のときの初期値
  uint8_t role = ROLE_BOTH;
  uint32_t seen[MAX_NODES] = {};
  uint8_t channel = 0;         // 最後に全機が揃ったチャンネル（0 = 記録なし）
  csi_rec::RecState rec;       // 最後に採った記録の状態
  bool ok = false;             // 登録済みで、起動回数も進められた
  const char *reason = "not_grouped";  // ok でない理由
};

inline const char *role_name(uint8_t role) {
  return role == ROLE_TX ? "tx" : role == ROLE_RX ? "rx" : "both";
}

// 起動時に 1 回: 設定を読み、起動回数を 1 増やす。電波を出す前に呼ぶ。
inline State begin() {
  State st;
  Preferences p;
  if (!p.begin(NVS_NS, false)) {
    st.reason = "nvs_open";
    return st;
  }
  if (!p.isKey(PREF_CFG)) {
    p.end();
    return st;
  }
  const bool read_ok = p.getBytesLength(PREF_CFG) == sizeof(Config) &&
                       p.getBytes(PREF_CFG, &st.cfg, sizeof(Config)) == sizeof(Config) &&
                       st.cfg.version == CONFIG_VERSION && st.cfg.gid != 0 && st.cfg.node >= 1 &&
                       st.cfg.node <= MAX_NODES &&
                       p.getBytesLength(PREF_KEY) == KEY_LEN &&
                       p.getBytes(PREF_KEY, st.key, KEY_LEN) == KEY_LEN;
  const uint32_t prev = p.getUInt(PREF_BOOT, 0);
  st.boot0 = p.getUInt(PREF_BOOT0, 0);
  if (!read_ok || prev < BOOT_INIT_MIN || prev == UINT32_MAX) {
    p.end();
    st = State();
    st.reason = "nvs_bad";
    return st;
  }
  const uint8_t role = p.getUChar(PREF_ROLE, ROLE_BOTH);
  st.role = role >= ROLE_TX && role <= ROLE_BOTH ? role : ROLE_BOTH;
  if (p.getBytesLength(PREF_SEEN) == sizeof(st.seen)) p.getBytes(PREF_SEEN, st.seen, sizeof(st.seen));
  st.channel = p.getUChar(PREF_CH, 0);
  if (p.getBytesLength(PREF_REC) == sizeof(st.rec)) p.getBytes(PREF_REC, &st.rec, sizeof(st.rec));
  const uint32_t next = prev + 1;
  const bool boot_ok = p.putUInt(PREF_BOOT, next) == sizeof(next) && p.getUInt(PREF_BOOT, 0) == next;
  p.end();
  if (!boot_ok) {
    st.reason = "nvs_boot";
    return st;
  }
  st.boot = next;
  st.ok = true;
  st.reason = "-";
  return st;
}

// GROUPSET の引数を確かめて NVS に置く。成功なら nullptr、失敗なら理由。
// 同じグループに登録し直すとき、初期値が今の起動回数以下なら断る（番号が過去の記録と重なる）。
inline const char *store(char *arg, const uint8_t own_mac[MAC_LEN], const State &now) {
  Config cfg;
  uint32_t boot_init = 0;
  uint8_t key[KEY_LEN] = {};
  const char *reason = parse(arg, own_mac, &cfg, &boot_init, key);
  if (reason == nullptr && now.cfg.gid == cfg.gid && boot_init <= now.boot) reason = "boot_not_newer";
  if (reason != nullptr) {
    memset(key, 0, sizeof(key));
    return reason;
  }
  // 鍵が同じなら、同じ MAC の機の起動回数を引き継ぐ（登録し直しで前の命令が通るようにしない）
  uint32_t seen[MAX_NODES] = {};
  if (memcmp(key, now.key, KEY_LEN) == 0) {
    for (size_t i = 0; i < MAX_NODES; i++) {
      if (memcmp(cfg.macs[i], now.cfg.macs[i], MAC_LEN) == 0) seen[i] = now.seen[i];
    }
  }
  Preferences p;
  if (!p.begin(NVS_NS, false)) {
    memset(key, 0, sizeof(key));
    return "nvs_open";
  }
  // 途中で失敗したら未登録に戻る（cfg を最後に書く。cfg が無ければ未登録）
  const bool ok = p.clear() && p.putBytes(PREF_KEY, key, KEY_LEN) == KEY_LEN &&
                  p.putUInt(PREF_BOOT, boot_init) == sizeof(boot_init) &&
                  p.putUInt(PREF_BOOT0, boot_init) == sizeof(boot_init) &&
                  p.putUChar(PREF_ROLE, now.role) == sizeof(now.role) &&
                  p.putBytes(PREF_SEEN, seen, sizeof(seen)) == sizeof(seen) &&
                  p.putBytes(PREF_CFG, &cfg, sizeof(cfg)) == sizeof(cfg);
  p.end();
  memset(key, 0, sizeof(key));
  return ok ? nullptr : "nvs_write";
}

// GROUPCLEAR: 名前空間ごと消す。成功なら nullptr、失敗なら理由。
inline const char *clear() {
  Preferences p;
  if (!p.begin(NVS_NS, false)) return "nvs_open";
  const bool ok = p.clear();
  p.end();
  return ok ? nullptr : "nvs_clear";
}

// 新しい一覧だけを置き換える（鍵・起動回数・役割・チャンネル・記録の状態は残す）。読み戻して確かめる。
// NVS は 1 つの値を「新しいものを書き終えてから古いものを消す」ので、途中で電源が切れても、
// 前の一覧か新しい一覧のどちらかが残る。
// seen は、機番号の MAC が変わった所だけ 0 に戻す（前の機の起動回数で、新しい機の命令を捨てない）
inline bool save_config(const Config &cfg, const State &now) {
  Preferences p;
  if (!p.begin(NVS_NS, false)) return false;
  Config back;
  bool ok = p.putBytes(PREF_CFG, &cfg, sizeof(cfg)) == sizeof(cfg) &&
            p.getBytes(PREF_CFG, &back, sizeof(back)) == sizeof(back) && memcmp(&back, &cfg, sizeof(cfg)) == 0;
  if (ok) {
    uint32_t seen[MAX_NODES] = {};
    for (size_t i = 0; i < MAX_NODES; i++) {
      if (memcmp(cfg.macs[i], now.cfg.macs[i], MAC_LEN) == 0) seen[i] = now.seen[i];
    }
    ok = p.putBytes(PREF_SEEN, seen, sizeof(seen)) == sizeof(seen);
  }
  p.end();
  return ok;
}

inline bool save_role(uint8_t role) {
  Preferences p;
  if (!p.begin(NVS_NS, false)) return false;
  const bool ok = p.putUChar(PREF_ROLE, role) == sizeof(role);
  p.end();
  return ok;
}

inline bool save_channel(uint8_t channel) {
  Preferences p;
  if (!p.begin(NVS_NS, false)) return false;
  const bool ok = p.putUChar(PREF_CH, channel) == sizeof(channel);
  p.end();
  return ok;
}

inline bool save_rec(const csi_rec::RecState &rec) {
  Preferences p;
  if (!p.begin(NVS_NS, false)) return false;
  const bool ok = p.putBytes(PREF_REC, &rec, sizeof(rec)) == sizeof(rec);
  p.end();
  return ok;
}

inline bool save_seen(const uint32_t seen[MAX_NODES]) {
  Preferences p;
  if (!p.begin(NVS_NS, false)) return false;
  const size_t n = sizeof(uint32_t) * MAX_NODES;
  const bool ok = p.putBytes(PREF_SEEN, seen, n) == n;
  p.end();
  return ok;
}

// 応答を出し切ってから再起動する（設定は次の起動で読む）。
inline void restart() {
  Serial.flush();
  delay(REBOOT_DELAY_MS);
  ESP.restart();
}

}  // namespace csi_group
