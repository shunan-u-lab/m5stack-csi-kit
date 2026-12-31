// csi-node の SD への記録（ファイルを開く・閉じる・切り替える・立て直す・取り出す）。
//
// いつ開くか・閉じるかは main.cpp が決める（グループで共有する記録の状態に従う）。ここは 1 台の SD だけを見る。
// SD への書き込みそのものは firmware/shared/CsiSd（csi-rx と共用）。
// 形は 2 つ: 詰めた形式（.csb。既定）と CSV（.csv。SDFMT CSV。シリアルと同じ行）。
#pragma once

#include <Arduino.h>
#include <freertos/FreeRTOS.h>
#include <freertos/semphr.h>

#include <CsiLcdText.h>
#include <CsiRecordCore.h>

namespace node_rec {

// 他の機にも伝える SD の状態（番号は電波に載る。変えない）
enum class Sd : uint8_t { NO_CARD = 0, READY = 1, RECORDING = 2, ERROR = 3 };

struct Counts {
  uint32_t rows;       // SD に渡した CSI の行（このセッション）
  uint32_t rows_lost;  // バッファがあふれて捨てた行（同上）
};

// print_header は、開くファイルの見出しを書く（start_in_ms = 記録を始めるまでの時間）
using HeaderFn = void (*)(Print &out, const char *source, int32_t start_in_ms);
// feed は、ファイルの転送の間も呼ぶ（合図を送る・ウォッチドッグに知らせる）
void begin(SemaphoreHandle_t bus_lock, HeaderFn print_header, void (*feed)());

Sd state();
bool is_open();          // 記録したい（開いているか、立て直し中）
bool packed();
bool open(uint32_t sid, uint32_t boot, uint8_t node, const char *source, int32_t start_in_ms);
void close(const char *source);
void rows(bool on);      // CSI の行を受け付けるか（開始の時刻まで・停止の後は受け付けない）
bool rows_on();
void row(const csi_rec::Row &row, const csi_rec::Radio &radio);  // 詰めた形式（書き出しタスクから）
void line(const char *text, size_t n);                           // CSV の CSI の行（同上）
void text(const char *text, size_t n);                           // # の行（改行つき）
Counts counts();
void poll();             // loop から毎回: 確定・切り替え・立て直し
void report();           // 1 秒ごと: # sdstat（記録中だけ）
const char *file_name();
csi_text::SdView view();  // 液晶に出す様子（文字列は次に呼ぶまで有効。loop からだけ呼ぶ）

// SDLS・SDGET・SDRM・SDINFO・SDROTATE・SDEVENTS・SDFMT（と試験用の SDFAULT）なら処理して true
bool command(const char *line);

}  // namespace node_rec
