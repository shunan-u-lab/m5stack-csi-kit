// csi-node の SD への記録（node_rec.h の説明を参照）。立て直しの考え方は docs/decisions/0006。
#include "node_rec.h"

#include <Preferences.h>

#include <atomic>

#include <CsiBoot.h>
#include <CsiButtons.h>
#include <sd_log.h>

#include "node_log.h"
#include "node_time.h"

#ifndef CSI_NODE_TEST
#define CSI_NODE_TEST 0
#endif

namespace node_rec {
namespace {

constexpr size_t HEADER_MAX = 3072;        // 見出し [byte]（16 台の一覧が入る長さ）
constexpr uint32_t BLOCK_AGE_MS = 500;     // 詰めたブロックをためておく上限 [ms]（電源断で失う分を抑える）
constexpr uint32_t ROTATE_SEC_DEFAULT = 3600;  // ファイルを切り替える間隔 [sec]
constexpr uint32_t ROTATE_SEC_MIN = 10;
constexpr uint32_t ROTATE_SEC_MAX = 86400;
constexpr uint32_t ROTATE_RETRY_MS = 1000;
constexpr uint32_t RECOVER_RETRY_MS = 5000;    // 付け直しを繰り返す間隔 [ms]
constexpr uint32_t CARD_CHECK_MS = 2000;   // 待機中に、カードが差さっているかを確かめる間隔 [ms]
constexpr uint32_t CARD_RETRY_MS = 5000;   // カードが無いとき、差されたかを確かめる間隔 [ms]
constexpr uint32_t PAUSE_SETTLE_MS = 20;       // シリアルを止めてから、書きかけの行が出終わるまで [ms]
constexpr uint64_t BYTES_PER_MIB = 1024ULL * 1024ULL;
constexpr const char *PREFS_NS = "csi_node";
constexpr const char *PREF_FMT = "sdfmt";      // 1 = 詰めた形式、0 = CSV

HeaderFn g_print_header = nullptr;
void (*g_feed)() = nullptr;
bool g_packed = true;
bool g_file_packed = true;   // 今開いているファイルの形（途中で SDFMT を変えても混ざらないように）

SemaphoreHandle_t g_lock = nullptr;  // g_block の鍵（書き出しタスクと loop）
csi_rec::BlockBuilder g_block;
uint32_t g_block_ms = 0;             // 今のブロックに初めて足した時刻 [ms]
std::atomic<bool> g_rows_on{false};
std::atomic<uint32_t> g_rows{0};
std::atomic<uint32_t> g_rows_lost{0};

uint32_t g_sid = 0;
uint32_t g_boot = 0;
uint8_t g_node = 0;
bool g_open = false;        // 記録したい（開いているか、立て直し中）
bool g_recovering = false;
uint32_t g_recover_next_ms = 0;
uint32_t g_recover_since_ms = 0;
uint32_t g_recover_tries = 0;
uint32_t g_recoveries = 0;  // 起動から立て直した回数
uint32_t g_card_check_ms = 0;  // 待機中にカードを確かめた時刻 [ms]
uint64_t g_lost_bytes = 0;  // この記録で、立て直す前のファイルに書いた量 [byte]
char g_lost_name[sd_log::NAME_LEN] = "-";
char g_lost_reason[sd_log::ERROR_LEN] = "-";
uint32_t g_rotate_sec = ROTATE_SEC_DEFAULT;
uint32_t g_rotate_retry_ms = 0;

class HeaderBuf : public Print {
 public:
  size_t write(uint8_t c) override {
    if (len_ >= sizeof(buf_)) return 0;
    buf_[len_++] = static_cast<char>(c);
    return 1;
  }
  void clear() { len_ = 0; }
  const char *data() const { return buf_; }
  size_t size() const { return len_; }

 private:
  char buf_[HEADER_MAX] = {};
  size_t len_ = 0;
};
HeaderBuf g_header;  // loop だけが使う（大きいのでスタックに置かない）

class Lock {
 public:
  Lock() { xSemaphoreTake(g_lock, portMAX_DELAY); }
  ~Lock() { xSemaphoreGive(g_lock); }
};

// たまったブロックを SD の待ち行列に置く（鍵を持って呼ぶ）
void emit_block() {
  if (g_block.empty()) return;
  const uint32_t rows = g_block.rows();
  const size_t n = g_block.finish();
  if (sd_log::append(reinterpret_cast<const char *>(g_block.data()), n)) {
    g_rows += rows;
  } else {
    g_rows_lost += rows;
  }
  g_block.clear();
}

void add_text(const char *text, size_t n) {
  while (n > 0 && (text[n - 1] == '\n' || text[n - 1] == '\r')) n--;
  while (n > 0 && text[0] == '\n') {
    text++;
    n--;
  }
  if (n == 0) return;
  if (g_block.empty()) g_block_ms = millis();
  if (g_block.add_text(text, n)) return;
  emit_block();
  g_block_ms = millis();
  g_block.add_text(text, n);
}

// 見出しを作り、ファイルに書く形（詰めた形式なら 1 ブロック）にする。鍵を持って呼ぶ
void build_header(const char *source, int32_t start_in_ms, const char **data, size_t *len) {
  g_header.clear();
  g_print_header(g_header, source, start_in_ms);
  *data = g_header.data();
  *len = g_header.size();
  if (!g_file_packed) return;
  const char *p = g_header.data();
  const char *end = p + g_header.size();
  while (p < end) {
    const char *nl = static_cast<const char *>(memchr(p, '\n', end - p));
    const size_t n = nl != nullptr ? nl - p : end - p;
    if (n > 0) g_block.add_text(p, n);  // HEADER_MAX は 1 ブロックに収まる
    p += n + 1;
  }
  *len = g_block.finish();
  *data = reinterpret_cast<const char *>(g_block.data());
}

bool open_file(const char *source, int32_t start_in_ms) {
  bool ok = false;
  char name[sd_log::NAME_LEN] = "";
  {
    Lock lock;
    g_file_packed = g_packed;
    sd_log::set_extension(g_file_packed ? "csb" : "csv");
    g_block.begin(g_sid, g_boot, g_node);
    const char *data = nullptr;
    size_t len = 0;
    build_header(source, start_in_ms, &data, &len);
    ok = sd_log::start(data, len, name, sizeof(name));
    g_block.clear();
  }
  if (!ok) {
    note_printf("# err cmd=SDOPEN source=%s reason=%s\n", source, sd_log::status().last_error);
    return false;
  }
  note_printf("# sd start name=%s source=%s\n", name, source);  // ファイルにも入る
  return true;
}

void begin_recover(const char *reason, int err_no) {
  const sd_log::Status st = sd_log::status();
  strncpy(g_lost_name, st.name[0] ? st.name : "-", sizeof(g_lost_name) - 1);
  strncpy(g_lost_reason, reason, sizeof(g_lost_reason) - 1);
  note_printf("# sd fail name=%s reason=%s errno=%d bytes=%llu synced=%llu status_fail=%lu "
              "disk_fail=%lu disk_retry=%lu read_fail=%lu\n",
              g_lost_name, reason, err_no, (unsigned long long)st.bytes,
              (unsigned long long)st.synced_bytes, (unsigned long)st.status_fail,
              (unsigned long)st.disk_fail, (unsigned long)st.disk_retry, (unsigned long)st.read_fail);
  sd_log::abort();
  g_recovering = true;
  g_recover_tries = 0;
  g_recover_since_ms = millis();
  g_recover_next_ms = g_recover_since_ms;
}

// 書けなくなったら ① 開き直す → ② カードを付け直して開く → ③ RECOVER_RETRY_MS ごとに ② を繰り返す
void poll_recover() {
  if (!g_recovering) {
    if (!sd_log::failed()) return;
    const sd_log::Status st = sd_log::status();
    g_lost_bytes += st.total_bytes;
    begin_recover(st.first_error, st.first_errno);
  }
  if (static_cast<int32_t>(millis() - g_recover_next_ms) < 0) return;
  g_recover_tries++;
  int stage = 0;
  if (g_recover_tries == 1 && sd_log::status().mounted && open_file("recover", 0)) {
    stage = 1;
  } else if (sd_log::remount() && open_file("recover", 0)) {
    stage = 2;
  }
  if (stage == 0) {
    g_recover_next_ms = millis() + RECOVER_RETRY_MS;
    return;
  }
  const uint32_t down_ms = millis() - g_recover_since_ms;
  g_recovering = false;
  g_recoveries++;
  note_printf("# sd recover from=%s reason=%s stage=%d tries=%lu down_ms=%lu recoveries=%lu\n",
              g_lost_name, g_lost_reason, stage, (unsigned long)g_recover_tries, (unsigned long)down_ms,
              (unsigned long)g_recoveries);
  sd_log::record_event(sd_log::EventKind::RECOVER, static_cast<int16_t>(stage), down_ms, down_ms,
                       g_recover_tries);
}

void poll_rotate() {
  if (g_rotate_sec == 0 || g_recovering || !sd_log::recording() || sd_log::failed()) return;
  const sd_log::Status st = sd_log::status();
  const uint32_t now = millis();
  if (st.rotate_pending || now - st.file_started_ms < g_rotate_sec * 1000UL) return;
  if (g_rotate_retry_ms != 0 && static_cast<int32_t>(now - g_rotate_retry_ms) < 0) return;
  note_printf("# sd rotate from=%s part=%lu bytes=%llu\n", st.name, (unsigned long)st.part,
              (unsigned long long)st.bytes);  // 前のファイルの最後の行
  bool ok = false;
  {
    Lock lock;
    emit_block();  // ここまでの行は前のファイルに入る
    const char *data = nullptr;
    size_t len = 0;
    build_header("rotate", 0, &data, &len);
    ok = sd_log::rotate(data, len);
    g_block.clear();
  }
  g_rotate_retry_ms = ok ? 0 : now + ROTATE_RETRY_MS;
  if (!ok) note_printf("# err cmd=SDROTATE reason=busy name=%s\n", st.name);
}

void command_info() {
  const sd_log::Status st = sd_log::status();
  note_printf("# sd info mounted=%u recording=%u name=%s format=%s bytes=%llu total_bytes=%llu part=%lu "
              "rotate_sec=%lu dropped_lines=%lu write_max_ms=%lu flush_max_ms=%lu buffer_high=%lu "
              "errors=%lu last_error=%s free_mb=%llu time_known=%u time_source=%s\n",
              st.mounted ? 1u : 0u, st.recording ? 1u : 0u, st.name[0] ? st.name : "-",
              g_packed ? "pack" : "csv", (unsigned long long)st.bytes,
              (unsigned long long)st.total_bytes, (unsigned long)st.part, (unsigned long)g_rotate_sec,
              (unsigned long)st.dropped_lines, (unsigned long)st.write_max_ms,
              (unsigned long)st.flush_max_ms, (unsigned long)st.buffer_high, (unsigned long)st.errors,
              st.last_error[0] ? st.last_error : "-",
              (unsigned long long)(st.free_bytes / BYTES_PER_MIB), node_time::known() ? 1u : 0u,
              node_time::source_name());
}

void command_get(const char *arg) {
  char name[sd_log::NAME_LEN] = {};
  unsigned long offset = 0;
  if (sscanf(arg, "%15s %lu", name, &offset) < 1) {
    note_printf("# err cmd=SDGET reason=bad_arg\n");
    return;
  }
  if (sd_log::recording()) {
    note_printf("# err cmd=SDGET reason=recording\n");
    return;
  }
  g_serial_paused = true;  // CSI の行と # の行を止める（書きかけの行は出し終わるのを待つ）
  delay(PAUSE_SETTLE_MS);
  Serial.flush();
  const int64_t sent = sd_log::send(name, static_cast<uint32_t>(offset), Serial, g_feed);
  Serial.flush();
  g_serial_paused = false;
  // 途中でやめたとき（SEND_ABORTED）は # sd get abort が出ている。2 行目を出すと PC が次の応答と取り違える
  if (sent < 0 && sent != sd_log::SEND_ABORTED) note_printf("# err cmd=SDGET reason=cannot_read name=%s\n", name);
}

void command_list() {
  g_serial_paused = true;  // 一覧の行に CSI の行が割り込まないように
  delay(PAUSE_SETTLE_MS);
  const bool ok = sd_log::list(Serial);
  g_serial_paused = false;
  if (ok) {
    note_printf("# sd ls done\n");
  } else {
    note_printf("# err cmd=SDLS reason=%s\n", sd_log::recording() ? "recording" : "no_card");
  }
}

void command_remove(const char *name) {
  sd_log::RemoveResult r = {};
  if (!sd_log::remove(name, &r)) {
    note_printf("# err cmd=SDRM reason=%s name=%s\n", sd_log::recording() ? "recording" : "cannot_remove",
                name);
    return;
  }
  const long long freed = static_cast<long long>(r.free_after) - static_cast<long long>(r.free_before);
  note_printf("# ack cmd=SDRM name=%s bytes=%llu free_before_mb=%llu free_after_mb=%llu freed_mb=%lld\n",
              name, (unsigned long long)r.bytes, (unsigned long long)(r.free_before / BYTES_PER_MIB),
              (unsigned long long)(r.free_after / BYTES_PER_MIB),
              freed / static_cast<long long>(BYTES_PER_MIB));
}

void command_rotate(const char *arg) {
  char *end = nullptr;
  const unsigned long sec = strtoul(arg, &end, 10);
  if (end == arg || *end != '\0' || (sec != 0 && (sec < ROTATE_SEC_MIN || sec > ROTATE_SEC_MAX))) {
    note_printf("# err cmd=SDROTATE reason=bad_arg min=%lu max=%lu\n", (unsigned long)ROTATE_SEC_MIN,
                (unsigned long)ROTATE_SEC_MAX);
    return;
  }
  g_rotate_sec = static_cast<uint32_t>(sec);
  note_printf("# ack cmd=SDROTATE sec=%lu\n", sec);
}

void command_format(const char *arg) {
  const bool pack = strcmp(arg, "PACK") == 0;
  if (!pack && strcmp(arg, "CSV") != 0) {
    note_printf("# err cmd=SDFMT reason=bad_arg\n");
    return;
  }
  Preferences p;
  if (!p.begin(PREFS_NS, false) || p.putUChar(PREF_FMT, pack ? 1 : 0) != 1) {
    note_printf("# err cmd=SDFMT reason=nvs\n");
    return;
  }
  p.end();
  g_packed = pack;  // 次に開くファイルから
  note_printf("# ack cmd=SDFMT format=%s\n", pack ? "pack" : "csv");
}

}  // namespace

void begin(SemaphoreHandle_t bus_lock, HeaderFn print_header, void (*feed)()) {
  g_print_header = print_header;
  g_feed = feed;
  g_lock = xSemaphoreCreateMutex();
  Preferences p;
  if (p.begin(PREFS_NS, true)) {
    g_packed = p.getUChar(PREF_FMT, 1) != 0;
    p.end();
  }
  sd_log::set_clock(node_time::unix_sec);
  const bool ok = g_lock != nullptr && bus_lock != nullptr && sd_log::begin(bus_lock);
  const sd_log::Status st = sd_log::status();
  note_printf("# sd mounted=%u free_mb=%llu reason=%s format=%s buttons=A:start,B:stop,C:mark "
              "heap_free=%u\n",
              ok ? 1u : 0u, (unsigned long long)(st.free_bytes / BYTES_PER_MIB), ok ? "-" : st.last_error,
              g_packed ? "pack" : "csv", (unsigned)ESP.getFreeHeap());
}

Sd state() {
  if (g_recovering) return Sd::ERROR;
  const sd_log::Status st = sd_log::status();
  if (st.recording) return sd_log::failed() ? Sd::ERROR : Sd::RECORDING;
  return st.mounted ? Sd::READY : Sd::NO_CARD;
}

bool is_open() { return g_open; }
bool packed() { return g_file_packed; }

bool open(uint32_t sid, uint32_t boot, uint8_t node, const char *source, int32_t start_in_ms) {
  g_sid = sid;
  g_boot = boot;
  g_node = node;
  g_rows = 0;
  g_rows_lost = 0;
  g_lost_bytes = 0;
  g_recover_tries = 0;
  g_rows_on = false;
  // カードが無ければ 1 回だけ付け直してみる（起動の後に差されたカード）。それでも無ければ記録しない
  if (!sd_log::status().mounted && !sd_log::remount()) {
    note_printf("# sd none sid=%08lx (no card)\n", (unsigned long)sid);
    return false;
  }
  g_open = true;
  if (!open_file(source, start_in_ms)) begin_recover("open_failed", 0);
  return true;
}

void close(const char *source) {
  g_rows_on = false;
  if (!g_open) return;
  g_open = false;
  if (g_recovering) {
    g_recovering = false;
    note_printf("# sd stop name=%s source=%s recovering=1 tries=%lu\n", g_lost_name, source,
                (unsigned long)g_recover_tries);
    return;
  }
  {
    Lock lock;
    emit_block();
  }
  const sd_log::Status st = sd_log::status();
  note_printf("# sd stop name=%s source=%s bytes=%llu total_bytes=%llu part=%lu rows=%lu rows_lost=%lu "
              "write_max_ms=%lu flush_max_ms=%lu rotate_max_ms=%lu buffer_high=%lu\n",
              st.name, source, (unsigned long long)st.bytes, (unsigned long long)st.total_bytes,
              (unsigned long)st.part, (unsigned long)g_rows.load(), (unsigned long)g_rows_lost.load(),
              (unsigned long)st.write_max_ms, (unsigned long)st.flush_max_ms,
              (unsigned long)st.rotate_max_ms, (unsigned long)st.buffer_high);  // ファイルの最後の行
  {
    Lock lock;
    emit_block();
  }
  sd_log::stop();
}

void rows(bool on) { g_rows_on = on; }
bool rows_on() { return g_rows_on.load() && sd_log::recording(); }

void row(const csi_rec::Row &row, const csi_rec::Radio &radio) {
  Lock lock;
  if (!sd_log::recording()) return;
  if (g_block.empty()) g_block_ms = millis();
  if (g_block.add_row(row, radio)) return;
  emit_block();
  g_block_ms = millis();
  g_block.add_row(row, radio);
}

void line(const char *text, size_t n) {
  if (sd_log::append(text, n)) {
    g_rows++;
  } else {
    g_rows_lost++;
  }
}

void text(const char *text, size_t n) {
  if (!sd_log::recording()) return;
  if (!g_file_packed) {
    sd_log::append(text, n);
    return;
  }
  Lock lock;
  add_text(text, n);
}

Counts counts() { return {g_rows.load(), g_rows_lost.load()}; }

// 記録していない間の抜き差しに気づく。抜けていれば「カードなし」にし、差されたら付け直す
static void poll_card() {
  const bool had = sd_log::status().mounted;
  if (millis() - g_card_check_ms < (had ? CARD_CHECK_MS : CARD_RETRY_MS)) return;
  const uint32_t t0 = millis();
  if (!had || !sd_log::card_present()) {
    // 抜けたときも付け直してみる（すぐ差し直した・一度だけ答えなかった場合は、そのまま使える）
    const bool ok = sd_log::remount();
    if (ok || had) {
      note_printf("# sd card %s dur_ms=%lu free_mb=%llu\n", ok ? "mounted" : "removed",
                  (unsigned long)(millis() - t0),
                  (unsigned long long)(ok ? sd_log::status().free_bytes / BYTES_PER_MIB : 0));
    }
  }
  g_card_check_ms = millis();
}

void poll() {
  if (!g_open) {
    poll_card();
    return;
  }
  if (g_file_packed) {
    Lock lock;
    if (!g_block.empty() && millis() - g_block_ms >= BLOCK_AGE_MS) emit_block();
  }
  poll_recover();
  poll_rotate();
}

void report() {
  if (!sd_log::recording()) return;
  const sd_log::Status st = sd_log::status();
  note_printf("# sdstat name=%s bytes=%llu rows=%lu rows_lost=%lu dropped_lines=%lu write_max_ms=%lu "
              "flush_max_ms=%lu buffer_high=%lu disk_retry=%lu disk_fail=%lu errors=%lu\n",
              st.name, (unsigned long long)st.bytes, (unsigned long)g_rows.load(),
              (unsigned long)g_rows_lost.load(), (unsigned long)st.dropped_lines,
              (unsigned long)st.write_max_ms, (unsigned long)st.flush_max_ms,
              (unsigned long)st.buffer_high, (unsigned long)st.disk_retry, (unsigned long)st.disk_fail,
              (unsigned long)st.errors);
}

const char *file_name() {
  static char s_name[sd_log::NAME_LEN];
  const sd_log::Status st = sd_log::status();
  memcpy(s_name, st.name, sizeof(s_name));
  return s_name[0] ? s_name : "-";
}

csi_text::SdView view() {
  static char s_name[sd_log::NAME_LEN];
  const sd_log::Status st = sd_log::status();
  memcpy(s_name, st.name, sizeof(s_name));
  csi_text::SdView v;
  v.mounted = st.mounted;
  v.recording = st.recording;
  v.recovering = g_recovering || (st.recording && sd_log::failed());
  v.tries = g_recover_tries;
  v.reason = g_recovering ? g_lost_reason : "";
  v.name = s_name;
  v.bytes = st.bytes;
  v.total_bytes = g_lost_bytes + st.total_bytes;
  v.free_bytes = st.free_bytes;
  v.card_bytes = st.card_bytes;
  v.rows_lost = g_rows_lost.load();
  return v;
}

bool command(const char *line) {
  if (strcmp(line, "SDLS") == 0) {
    command_list();
  } else if (strncmp(line, "SDGET ", 6) == 0) {
    command_get(line + 6);
  } else if (strncmp(line, "SDRM ", 5) == 0) {
    command_remove(line + 5);
  } else if (strcmp(line, "SDINFO") == 0) {
    command_info();
  } else if (strncmp(line, "SDROTATE ", 9) == 0) {
    command_rotate(line + 9);
  } else if (strcmp(line, "SDEVENTS") == 0) {
    sd_log::print_events(Serial, false);
  } else if (strcmp(line, "SDEVENTS CLEAR") == 0) {
    sd_log::print_events(Serial, true);
  } else if (strncmp(line, "SDFMT ", 6) == 0) {
    command_format(line + 6);
#if CSI_NODE_TEST
  } else if (strncmp(line, "SDFAULT ", 8) == 0) {
    const uint32_t n = strtoul(line + 8, nullptr, 10);
    sd_log::inject_write_faults(n);
    note_printf("# ack cmd=SDFAULT n=%lu\n", (unsigned long)n);
#endif
  } else {
    return false;
  }
  return true;
}

}  // namespace node_rec
