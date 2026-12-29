// csi-node の日時（node_time.h の説明を参照）。
#include "node_time.h"

#include <Preferences.h>
#include <WiFi.h>
#include <esp_sntp.h>
#include <sys/time.h>
#include <time.h>

#include <CsiBoot.h>
#include <CsiGroupCore.h>

#include "node_log.h"

namespace node_time {
namespace {

constexpr const char *PREFS_NS = "csi";  // csi-rx と同じ置き場・同じ名前
constexpr const char *PREF_SSID = "ssid";
constexpr const char *PREF_PASS = "pass";
constexpr const char *PREF_TZ = "tz";
constexpr size_t SSID_MAX = 32;  // [byte]（IEEE 802.11 の上限）
constexpr size_t PASS_MAX = 63;  // [byte]（WPA2 の上限）
constexpr uint32_t JOIN_TIMEOUT_MS = 15000;  // Wi-Fi に接続するまで待つ時間 [ms]
constexpr uint32_t SYNC_TIMEOUT_MS = 10000;  // NTP の答えを待つ時間 [ms]
constexpr uint32_t LEAVE_TIMEOUT_MS = 1000;  // 切断を待つ時間 [ms]
constexpr uint32_t POLL_MS = 10;
constexpr const char *NTP_SERVER_1 = "ntp.nict.jp";
constexpr const char *NTP_SERVER_2 = "time.google.com";
constexpr int32_t SEC_PER_MIN = 60;
constexpr int32_t DEFAULT_TZ_SEC = 9 * 3600;  // 日本
constexpr long MAX_TZ_SEC = 14 * 3600;
constexpr int64_t MIN_UNIX_SEC = 1700000000LL;  // 2023 年より前の値は誤りとみなす
constexpr int64_t MS_FROM = 100000000000LL;     // TIME の値がこれ以上なら [ms]、未満なら [sec]
constexpr size_t ISO_LEN = 40;

Source g_source = NONE;
int64_t g_unix_ms_at_boot = 0;  // uptime_ms() == 0 のときの日時 [ms]
int16_t g_tz_min = 0;

void command_time(const char *arg) {
  long long value = 0;
  long tz_sec = 0;
  const int n = sscanf(arg, "%lld %ld", &value, &tz_sec);
  const int64_t ms = value >= MS_FROM ? value : value * 1000;
  if (n < 1 || ms < MIN_UNIX_SEC * 1000 || tz_sec < -MAX_TZ_SEC || tz_sec > MAX_TZ_SEC) {
    note_printf("# err cmd=TIME reason=bad_arg\n");
    return;
  }
  apply(ms, static_cast<int16_t>(tz_sec / SEC_PER_MIN), SERIAL_PC);
  char iso[ISO_LEN];
  format_iso(iso, sizeof(iso));
  note_printf("# ack cmd=TIME now=%s\n", iso);
}

// 16 進の文字列を out に戻す。成功なら長さ、失敗なら -1。
int hex_decode(const char *hex, char *out, size_t out_max) {
  const size_t n = strlen(hex);
  if (n % 2 != 0 || n / 2 > out_max) return -1;
  if (!csi_group::parse_hex(hex, reinterpret_cast<uint8_t *>(out), n / 2)) return -1;
  out[n / 2] = '\0';
  return static_cast<int>(n / 2);
}

// WIFISET <名前の16進> <パスワードの16進（空なら -）> <UTC からの差 秒>。応答に中身は出さない。
void command_wifi_set(char *arg) {
  const size_t len = strlen(arg);
  char *save = nullptr;
  const char *ssid_hex = strtok_r(arg, " ", &save);
  const char *pass_hex = strtok_r(nullptr, " ", &save);
  const char *tz_text = strtok_r(nullptr, " ", &save);
  char ssid[SSID_MAX + 1] = {};
  char pass[PASS_MAX + 1] = {};
  const int ssid_len = ssid_hex ? hex_decode(ssid_hex, ssid, SSID_MAX) : -1;
  const bool open = pass_hex != nullptr && strcmp(pass_hex, "-") == 0;
  const int pass_len = open ? 0 : (pass_hex ? hex_decode(pass_hex, pass, PASS_MAX) : -1);
  char *end = nullptr;
  const long tz = tz_text ? strtol(tz_text, &end, 10) : 0;
  const bool tz_ok = tz_text != nullptr && end != tz_text && *end == '\0' && tz >= -MAX_TZ_SEC &&
                     tz <= MAX_TZ_SEC;
  bool ok = false;
  const bool args_ok = ssid_len >= 1 && pass_len >= 0 && tz_ok;
  if (args_ok) {
    Preferences p;
    if (p.begin(PREFS_NS, false)) {
      p.putString(PREF_PASS, pass);
      ok = p.putString(PREF_SSID, ssid) == static_cast<size_t>(ssid_len) &&
           p.getString(PREF_PASS).length() == static_cast<size_t>(pass_len) &&
           p.putInt(PREF_TZ, static_cast<int32_t>(tz)) == sizeof(int32_t);
      p.end();
    }
  }
  memset(pass, 0, sizeof(pass));
  memset(arg, 0, len);  // 命令の受け口にパスワードを残さない
  if (!ok) {
    note_printf("# err cmd=WIFISET reason=%s\n", args_ok ? "nvs" : "bad_arg");
    return;
  }
  note_printf("# ack cmd=WIFISET tz_sec=%ld (used at next boot)\n", tz);
}

void command_wifi_clear() {
  Preferences p;
  if (!p.begin(PREFS_NS, false)) {
    note_printf("# err cmd=WIFICLEAR reason=nvs\n");
    return;
  }
  p.remove(PREF_SSID);
  p.remove(PREF_PASS);
  p.end();
  note_printf("# ack cmd=WIFICLEAR\n");
}

}  // namespace

int64_t uptime_ms() { return esp_timer_get_time() / 1000; }
Source source() { return g_source; }
const char *source_name() {
  switch (g_source) {
    case RELAY: return "relay";
    case SERIAL_PC: return "serial";
    case NTP: return "ntp";
    default: return "none";
  }
}
bool known() { return g_source != NONE; }
bool direct() { return g_source == SERIAL_PC || g_source == NTP; }
int64_t unix_ms() { return known() ? g_unix_ms_at_boot + uptime_ms() : 0; }
int64_t unix_sec() { return unix_ms() / 1000; }
int16_t tz_min() { return g_tz_min; }

void apply(int64_t unix_ms, int16_t tz_min, Source source) {
  g_unix_ms_at_boot = unix_ms - uptime_ms();
  g_tz_min = tz_min;
  g_source = source;
}

bool format_iso(char *out, size_t n, int32_t offset_ms) {
  if (!known()) return false;
  const int64_t local_ms = unix_ms() + offset_ms + static_cast<int64_t>(g_tz_min) * SEC_PER_MIN * 1000;
  const time_t sec = static_cast<time_t>(local_ms / 1000);
  struct tm tmv;
  gmtime_r(&sec, &tmv);
  char base[24];
  strftime(base, sizeof(base), "%Y-%m-%dT%H:%M:%S", &tmv);
  const int a = abs(g_tz_min);
  snprintf(out, n, "%s.%03d%c%02d:%02d", base, static_cast<int>(local_ms % 1000),
           g_tz_min < 0 ? '-' : '+', a / 60, a % 60);
  return true;
}

bool wifi_configured() {
  Preferences p;
  if (!p.begin(PREFS_NS, true)) return false;  // まだ何も書いていなければ開けない
  const bool yes = p.isKey(PREF_SSID);
  p.end();
  return yes;
}

void ntp_sync() {
  char ssid[SSID_MAX + 1] = {};
  char pass[PASS_MAX + 1] = {};
  int32_t tz = DEFAULT_TZ_SEC;
  {
    Preferences p;
    if (p.begin(PREFS_NS, true)) {
      if (p.isKey(PREF_SSID)) p.getString(PREF_SSID, ssid, sizeof(ssid));
      if (p.isKey(PREF_PASS)) p.getString(PREF_PASS, pass, sizeof(pass));
      tz = p.getInt(PREF_TZ, DEFAULT_TZ_SEC);
      p.end();
    }
  }
  if (ssid[0] == '\0') return;
  const uint32_t t0 = millis();
  WiFi.persistent(false);  // Arduino 側の NVS に接続先を書かない（置き場は PREFS_NS の 1 か所）
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(false);
  WiFi.begin(ssid, pass);
  memset(pass, 0, sizeof(pass));
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < JOIN_TIMEOUT_MS) csi_boot::wait_ms(POLL_MS);
  const uint32_t join_ms = millis() - t0;
  const char *reason = nullptr;
  if (WiFi.status() != WL_CONNECTED) {
    reason = "join_timeout";
  } else {
    configTime(0, 0, NTP_SERVER_1, NTP_SERVER_2);
    const uint32_t t1 = millis();
    while (time(nullptr) < MIN_UNIX_SEC && millis() - t1 < SYNC_TIMEOUT_MS) csi_boot::wait_ms(POLL_MS);
    if (time(nullptr) < MIN_UNIX_SEC) reason = "ntp_timeout";
    sntp_stop();  // 切断後に問い合わせ続けない
  }
  struct timeval tv = {};
  gettimeofday(&tv, nullptr);
  WiFi.disconnect(true);
  const uint32_t t2 = millis();
  while (WiFi.status() == WL_CONNECTED && millis() - t2 < LEAVE_TIMEOUT_MS) csi_boot::wait_ms(POLL_MS);
  WiFi.mode(WIFI_OFF);  // setup_radio が受信用に起動し直す
  if (reason != nullptr) {
    note_printf("# ntp ok=0 reason=%s join_ms=%lu\n", reason, (unsigned long)join_ms);
    return;
  }
  apply(static_cast<int64_t>(tv.tv_sec) * 1000 + tv.tv_usec / 1000,
        static_cast<int16_t>(tz / SEC_PER_MIN), NTP);
  char iso[ISO_LEN];
  format_iso(iso, sizeof(iso));
  note_printf("# ntp ok=1 now=%s join_ms=%lu total_ms=%lu\n", iso, (unsigned long)join_ms,
              (unsigned long)(millis() - t0));
}

bool command(char *line) {
  if (strncmp(line, "TIME ", 5) == 0) {
    command_time(line + 5);
  } else if (strncmp(line, "WIFISET ", 8) == 0) {
    command_wifi_set(line + 8);
  } else if (strcmp(line, "WIFICLEAR") == 0) {
    command_wifi_clear();
  } else {
    return false;
  }
  return true;
}

}  // namespace node_time
