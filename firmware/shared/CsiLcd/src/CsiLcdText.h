// 液晶の記録の行（経過時間・SD）の文字を作る。csi-node と csi-rx が使う。
//
// Arduino・ESP-IDF に頼らない（tests/test_lcd_text.py が PC の g++ でビルドして確かめる）。
#pragma once

#include <stddef.h>
#include <stdint.h>
#include <stdio.h>

namespace csi_text {

constexpr uint32_t MS_PER_SEC = 1000;
constexpr uint32_t SEC_PER_MIN = 60;
constexpr uint32_t SEC_PER_HOUR = 3600;
constexpr double BYTES_PER_MB = 1048576.0;
constexpr double BYTES_PER_GB = 1073741824.0;
constexpr uint64_t GB_FROM_BYTES = 1000ULL * 1048576ULL;  // これ以上は GB で出す（行に収まるように）

// SD の様子（csi-node は node_rec::view、csi-rx は sd_view が埋める）
struct SdView {
  bool mounted = false;
  bool recording = false;
  bool recovering = false;      // 書けなくなり、開き直しを繰り返している
  uint32_t tries = 0;           // 立て直しを試した回数
  const char *reason = "";      // 書けなくなった理由
  const char *name = "";        // 今のファイル名（"S0001.csb"）
  uint64_t bytes = 0;           // 今のファイルの量 [byte]
  uint64_t total_bytes = 0;     // この記録の量 [byte]（切り替え・立て直しの前のファイルも足す）
  uint64_t free_bytes = 0;      // 空き [byte]（カードを付けたとき・止めたときに測った値）
  uint64_t card_bytes = 0;      // カードで使える全体の量 [byte]
  uint32_t rows_lost = 0;       // SD に書けずに捨てた CSI の行
};

// 経過時間を "01:23:45" の形で書く（100 時間からは 3 桁）
inline void format_hms(char *out, size_t n, uint32_t sec) {
  snprintf(out, n, "%02lu:%02lu:%02lu", (unsigned long)(sec / SEC_PER_HOUR),
           (unsigned long)(sec % SEC_PER_HOUR / SEC_PER_MIN), (unsigned long)(sec % SEC_PER_MIN));
}

// 量を "45.1M" / "1.23G" の形で書く（MB = 2^20 byte）
inline void format_size(char *out, size_t n, uint64_t bytes) {
  if (bytes < GB_FROM_BYTES) {
    snprintf(out, n, "%.1fM", bytes / BYTES_PER_MB);
  } else {
    snprintf(out, n, "%.2fG", bytes / BYTES_PER_GB);
  }
}

// SD の行。目立たせる（赤字にする）なら true
inline bool format_sd(char *out, size_t n, const SdView &v) {
  if (v.recovering) {
    snprintf(out, n, "SD RETRY %lu %.12s", (unsigned long)v.tries, v.reason);
    return true;
  }
  if (v.recording) {
    if (v.rows_lost > 0) {
      snprintf(out, n, "%.5s DROP %lu", v.name, (unsigned long)v.rows_lost);
      return true;
    }
    char file_size[12];
    char total_size[12];
    format_size(file_size, sizeof(file_size), v.bytes);
    format_size(total_size, sizeof(total_size), v.total_bytes);
    snprintf(out, n, "%.5s %s all %s", v.name, file_size, total_size);
    return true;
  }
  if (!v.mounted) {
    snprintf(out, n, "SD none");
  } else {
    snprintf(out, n, "SD idle %.1f/%.1fGB", v.free_bytes / BYTES_PER_GB, v.card_bytes / BYTES_PER_GB);
  }
  return false;
}

}  // namespace csi_text
