// csi-node の日時（docs/decisions/0010 の 5・8）。
//
// 日時は PC の TIME・NTP・他の機の合図のどれかで知る。自分で知った機（direct）の値を、他の機が合図で受け取る。
// Wi-Fi の設定（WIFISET）は 1 台だけでよい。機どうしの細かい時計合わせには使わない（段階 3）。
#pragma once

#include <Arduino.h>

namespace node_time {

enum Source : uint8_t { NONE = 0, RELAY = 1, SERIAL_PC = 2, NTP = 3 };

int64_t uptime_ms();        // 起動からの時間 [ms]（一周しない）
Source source();
const char *source_name();
bool known();
bool direct();              // 自分で知った（TIME・NTP）
int64_t unix_ms();          // 今の日時 [ms]（分からなければ 0）
int64_t unix_sec();         // 同 [sec]（SD の出来事に付ける）
int16_t tz_min();           // UTC からの差 [分]
void apply(int64_t unix_ms, int16_t tz_min, Source source);
// 今から offset_ms 後の日時を "2027-01-15T14:00:00.250+09:00" の形で書く。分からなければ false
bool format_iso(char *out, size_t n, int32_t offset_ms = 0);

bool wifi_configured();
void ntp_sync();            // 手元の Wi-Fi につないで NTP で日時を取り、切断する（最大約 26 秒。無線を止めてから呼ぶ）

// TIME・WIFISET・WIFICLEAR なら処理して true
bool command(char *line);

}  // namespace node_time
