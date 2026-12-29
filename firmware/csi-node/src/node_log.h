// csi-node の出力（main.cpp が定義する）。1 行ごとにシリアルと、記録中なら SD に書く。
#pragma once

#include <Arduino.h>

constexpr size_t LOG_LINE_MAX = 640;  // 1 行の上限 [byte]

// # の行を書く（改行まで含める）。シリアルを止めている間（SD のファイルの転送中）は SD だけに書く
void note_printf(const char *fmt, ...) __attribute__((format(printf, 1, 2)));

extern volatile bool g_serial_paused;  // true の間、転送のデータに他の行を混ぜない
