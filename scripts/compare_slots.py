"""送る順番の入（on）・切（off）・同時（same）を、同じ場所で交互に記録して比べる（ADR 0010 の 9）.

    uv run python scripts/compare_slots.py run                  # 8 セット × 3 通り × 2 分
    uv run python scripts/compare_slots.py run --blocks 1 --seconds 20   # 短い試し
    uv run python scripts/compare_slots.py summary              # 集計だけ

グループの全機を USB でこの PC につなぎ、試験用のビルド（``same`` のため）を書いておく。
1 回ごとに、送り方を全機に送る → 全機の SD に記録 → 取り込む → ``csikit merge`` と同じ照合、を行い、
``<out-dir>/results.csv`` に 1 行足す。途中で止めても、同じ命令で続きから始まる。
順番はセットごとに入れ替える（周りの Wi-Fi の変化が 1 つの送り方に偏らないように）。

判定（始める前に決めた）: 届かなかった割合の「on − off」（セットごとの差）の 95 % 区間の上限が
``MARGIN_POINT`` 未満なら、順番を既定のままにする。

失敗時の挙動: 命令が断られた・全機が記録に入らない・取り込めないときは、記録を止めて終了コード 1。
条件が崩れた回（送り方が揃わない・途中で途切れた・時計が 2 つ以上）は ``valid=0`` で残し、
集計に使わず、次に実行したときにやり直す。SD のファイルは消さない。
"""

from __future__ import annotations

import argparse
import csv
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy import stats

from csikit import control, merge, mesh, ports

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = ROOT / "data" / "raw" / "slot-compare"
RESULTS = "results.csv"
MODES = ("on", "off", "same")
# セットごとの順番。初めの 3 つで、どの送り方も 1・2・3 番目に 1 回ずつ来る
ORDERS = (("on", "off", "same"), ("off", "same", "on"), ("same", "on", "off"),
          ("on", "same", "off"), ("off", "on", "same"), ("same", "off", "on"))
DEFAULT_BLOCKS = 8
DEFAULT_SECONDS = 120  # 1 回の記録の長さ [sec]
SETTLE_SEC = 3.0  # 送り方を変えてから記録を始めるまで [sec]
OPEN_SEC = 3.0  # 開始の命令から、全機がファイルを開くまで [sec]
CLOSE_SEC = 6.0  # 停止の命令から、全機がファイルを閉じるまで [sec]（ファームは約 3 秒）
FETCH_TIMEOUT_SEC = 600
MIN_LENGTH_RATIO = 0.95  # 記録の長さがこれより短ければ使わない
MARGIN_POINT = 1.0  # 「悪くない」とみなす差の上限 [ポイント]
CONFIDENCE = 0.95
FIELDS = ("block", "mode", "sid", "valid", "why", "loss_pct", "full_pct", "twice", "unexplained",
          "drift_max_ms", "min_gap_ms", "phases_ms", "paths_pct")


class CompareError(RuntimeError):
    """比べる記録を続けられない（理由つき）."""


@dataclass(frozen=True)
class Trial:
    """1 回分の記録."""

    block: int
    mode: str


def schedule(blocks: int) -> list[Trial]:
    """全部の回を、行う順に並べる."""
    return [Trial(b, mode) for b in range(blocks) for mode in ORDERS[b % len(ORDERS)]]


def read_results(path: Path) -> list[dict[str, str]]:
    """これまでの結果（無ければ空）."""
    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def append_result(path: Path, row: dict[str, str]) -> None:
    """結果を 1 行足す."""
    new = not path.exists()
    with path.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)


def pending(trials: Sequence[Trial], rows: Sequence[dict[str, str]]) -> list[Trial]:
    """まだ使える結果の無い回."""
    done = {(int(r["block"]), r["mode"]) for r in rows if r["valid"] == "1"}
    return [t for t in trials if (t.block, t.mode) not in done]


def min_gap_us(phases: dict[int, float]) -> float:
    """一巡の中で、最も近い 2 機の間隔 [us]（一巡の境目をまたいで測る）."""
    at = sorted(phases.values())
    if len(at) < 2:
        return float("nan")
    return min((b - a) % merge.ROUND_US
               for a, b in zip(at, [*at[1:], at[0]], strict=True))


def loss_pct(p: merge.Route) -> float:
    """送られて、受ける機も記録していた電波のうち、届かなかった割合 [%]."""
    sent = p.stored + p.skipped + p.lost + p.missed
    return 100 * p.missed / sent if sent else float("nan")


def summarize(trial: Trial, m: merge.Merged, nodes: int, seconds: float) -> dict[str, str]:
    """照合の結果から 1 行を作る（条件が崩れていれば valid=0 と理由）."""
    why = []
    if len(m.logs) != nodes:
        why.append("機が足りない")
    if any(log.slots != {trial.mode} for log in m.logs.values()):
        why.append("送り方が揃わない")
    if m.mesh_clocks != 1:
        why.append("時計が 1 つでない")
    if any(r.gaps for r in m.nodes):
        why.append("記録が途切れた")
    if m.length_sec < seconds * MIN_LENGTH_RATIO:
        why.append("短い")
    r = m.rounds
    return {
        "block": str(trial.block), "mode": trial.mode, "sid": m.sid,
        "valid": "0" if why else "1", "why": "・".join(why),
        "loss_pct": f"{np.mean([loss_pct(p) for p in m.paths]):.4f}",
        "full_pct": f"{100 * r.full / r.total:.2f}" if r else "",
        "twice": str(r.twice) if r else "", "unexplained": str(m.unexplained),
        "drift_max_ms": f"{m.drift_us[1] / 1000:.3f}" if m.drift_us else "",
        "min_gap_ms": f"{min_gap_us(m.phases) / 1000:.2f}",
        "phases_ms": " ".join(f"N{n}:{v / 1000:.2f}" for n, v in m.phases.items()),
        "paths_pct": " ".join(f"N{p.tx}>N{p.rx}:{loss_pct(p):.2f}" for p in m.paths),
    }


def paired(rows: Sequence[dict[str, str]], a: str, b: str) -> tuple[int, float, float, float]:
    """セットごとの「a − b」の、数・平均・95 % 区間の下と上 [ポイント]."""
    by = {(r["block"], r["mode"]): float(r["loss_pct"]) for r in rows if r["valid"] == "1"}
    d = np.array([by[k, a] - by[k, b] for k in sorted({k for k, _ in by})
                  if (k, a) in by and (k, b) in by])
    if len(d) < 2:
        return len(d), float(d.mean()) if len(d) else float("nan"), float("nan"), float("nan")
    half = float(stats.t.ppf((1 + CONFIDENCE) / 2, len(d) - 1) * d.std(ddof=1) / np.sqrt(len(d)))
    return len(d), float(d.mean()), float(d.mean()) - half, float(d.mean()) + half


def summary(rows: Sequence[dict[str, str]]) -> list[str]:
    """人が読む集計."""
    ok = [r for r in rows if r["valid"] == "1"]
    out = []
    for mode in MODES:
        mine = [r for r in ok if r["mode"] == mode]
        if not mine:
            continue
        loss = [float(r["loss_pct"]) for r in mine]
        full = [float(r["full_pct"]) for r in mine if r["full_pct"]]
        out.append(f"{mode}: {len(mine)} 本  届かない 平均 {np.mean(loss):.2f} %"
                   f"（{min(loss):.2f}〜{max(loss):.2f}）  全経路が揃った一巡 {np.mean(full):.1f} %"
                   f"  重複 {sum(int(r['twice'] or 0) for r in mine)}"
                   f"  説明のつかない差 {sum(int(r['unexplained']) for r in mine)}"
                   f"  時計のずれ 最大 {max(float(r['drift_max_ms'] or 0) for r in mine):.3f} ms"
                   f"  最も近い 2 機の間隔 {min(float(r['min_gap_ms']) for r in mine):.2f} ms〜")
    for a, b in (("on", "off"), ("same", "on")):
        n, mean, lo, hi = paired(ok, a, b)
        out.append(f"{a} − {b}: {mean:+.2f} ポイント（95 % 区間 {lo:+.2f}〜{hi:+.2f}・{n} セット）")
    n, _, _, hi = paired(ok, "on", "off")
    if n >= 2:
        verdict = "既定のまま" if hi < MARGIN_POINT else "条件を満たさない（既定を見直す）"
        out.append(f"判定（on − off の上限 < +{MARGIN_POINT:g} ポイント）: {verdict}")
    if bad := len(rows) - len(ok):
        out.append(f"使わなかった回: {bad}")
    return out


def set_mode(boards: Sequence[ports.Board], mode: str) -> None:
    """全機の送り方を変える.

    Raises:
        CompareError: 断られた（記録中・試験用のビルドでない）。
    """
    for b in boards:
        reply = control.send(b, f"SLOT {mode.upper()}")
        if not reply.ok or reply.fields.get("slot") != mode:
            hint = "（same は試験用のビルドだけ）" if mode == "same" else ""
            raise CompareError(f"N{b.node}: SLOT {mode.upper()} が断られました"
                               f"（{reply.reason}）{hint}")


def fetch(boards: Sequence[ports.Board], files: dict[int, str], folder: Path) -> None:
    """全機のファイルを同時に取り込む（scripts/sd_fetch.py を機ごとに 1 つ動かす）.

    Raises:
        CompareError: 取り込めない機がある。
    """
    folder.mkdir(parents=True, exist_ok=True)
    jobs = {b.node: subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "sd_fetch.py"), "--port", b.port, "--out-dir",
         str(folder), "--label", "slot", "--no-meta", "get", files[b.node]],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) for b in boards}
    failed = []
    for node, job in jobs.items():
        try:
            _, err = job.communicate(timeout=FETCH_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            job.kill()
            _, err = job.communicate()
        if job.returncode != 0:
            failed.append(f"N{node}: {err.strip().splitlines()[-1] if err.strip() else '不明'}")
    if failed:
        raise CompareError("取り込めません: " + " / ".join(failed))


def record(boards: Sequence[ports.Board], seconds: float,
           sleep: Callable[[float], None] = time.sleep) -> tuple[str, dict[int, str]]:
    """全機の SD に記録し、sid と機ごとのファイル名を返す.

    Raises:
        CompareError: 始められない・全機が記録に入らない・止められない。
    """
    reply = mesh.start(boards[0])
    if not reply.ok:
        raise CompareError(f"記録を始められません（{reply.reason}）")
    sid = reply.fields["sid"]
    files: dict[int, str] = {}
    try:
        sleep(OPEN_SEC)
        for b in boards:
            f = control.send(b, "MSTAT").fields
            if f.get("sid") != sid or f.get("sd") != "recording":
                raise CompareError(f"N{b.node} が記録していません（SD: {f.get('sd')}）")
            files[b.node] = f["file"].rsplit("/", 1)[-1]
        sleep(seconds)
    finally:
        stop = mesh.stop(boards[0])
    if not stop.ok:
        raise CompareError(f"記録を止められません（{stop.reason}）")
    sleep(CLOSE_SEC)
    return sid, files


def find_group() -> list[ports.Board]:
    """USB でつないだグループの全機（機番号の順）.

    Raises:
        CompareError: 全機が USB につながっていない。
    """
    found, _ = ports.find_boards(ports.list_ports())
    boards = sorted((b for b in found if b.role == "node" and b.paired), key=lambda b: b.node)
    if len(boards) < 2 or len(boards) != boards[0].nodes or len({b.gid for b in boards}) != 1:
        raise CompareError(f"グループの全機を USB でつないでください（見つかったのは "
                           f"{'・'.join(f'N{b.node}' for b in boards) or 'なし'}）")
    return boards


def run(args: argparse.Namespace) -> None:
    """残りの回を順に行う.

    Raises:
        CompareError: 続けられない。
    """
    results = args.out_dir / RESULTS
    args.out_dir.mkdir(parents=True, exist_ok=True)
    todo = pending(schedule(args.blocks), read_results(results))
    boards = find_group()
    print(f"残り {len(todo)} 回・{len(boards)} 台", flush=True)
    try:
        for i, trial in enumerate(todo, 1):
            set_mode(boards, trial.mode)
            time.sleep(SETTLE_SEC)
            sid, files = record(boards, args.seconds)
            folder = args.out_dir / sid
            fetch(boards, files, folder)
            m = merge.merge(merge.choose(merge.find(folder)[sid]), sid)
            row = summarize(trial, m, len(boards), args.seconds)
            append_result(results, row)
            print(f"[{i}/{len(todo)}] セット {trial.block + 1} {trial.mode}  {sid}  "
                  f"届かない {row['loss_pct']} %  時刻 {row['phases_ms']}  "
                  f"説明のつかない差 {row['unexplained']}  {row['why'] or 'OK'}", flush=True)
    finally:
        set_mode(boards, "on")


def main(argv: list[str] | None = None) -> int:
    """引数を読んで動かす."""
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("action", choices=("run", "summary"))
    parser.add_argument("--blocks", type=int, default=DEFAULT_BLOCKS, help="セットの数")
    parser.add_argument("--seconds", type=float, default=DEFAULT_SECONDS, help="1 回の長さ [秒]")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args(argv)
    if args.blocks < 1 or args.seconds <= 0:
        parser.error("--blocks は 1 以上、--seconds は 0 より大きい値")
    try:
        if args.action == "run":
            run(args)
        rows = read_results(args.out_dir / RESULTS)
        if not rows:
            raise CompareError(f"結果がありません: {args.out_dir / RESULTS}")
        print("\n".join(summary(rows)))
    except (CompareError, control.ControlError, merge.MergeError, OSError, KeyError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
